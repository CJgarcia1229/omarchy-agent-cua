# Set up and render a frame in Blender (real GUI, no accessibility tree)

`run.py` drives the real `/usr/bin/blender` inside a private nested Hyprland sandbox, only through the Agent CUA
MCP bridge, and checks the result on disk.

Task given to the agent: "In the default scene set the render resolution to 640 x 360, switch the render engine to
Workbench, set the output to PNG in the given temp folder, render the image and save it."

Blender draws all of its UI with OpenGL, so `get_window_state` returns no elements. Everything below is OCR
(`cua_locate`), pixel targeting (`click`, `move_cursor`), hotkeys and typing. Blender is started with a throw-away
`HOME` / `XDG_*` so no personal config, recent files or add-ons are loaded; its first-run "Quick Setup" splash is part
of the job. Blender's Python console, `--python` and `--background` are not used.

## Run

    python3 examples/blender-render/run.py                    # run, print steps and timings, clean up
    python3 examples/blender-render/run.py --keep             # leave the sandbox and temp dir
    python3 examples/blender-render/run.py --record out.mp4   # record the sandbox output (nested headless output only)

Requirements: Blender, a running Agent CUA setup (cua-driver + the Hyprland plugin), `grim` and `ffmpeg` (recording and
one pixel check only), tesseract (used by the bridge). Stdlib only; it imports `McpClient` from `tests/e2e_benchmark.py`.
The pixel coordinates are tuned for the default 1280x720 sandbox.

## Goals / steps (in order)

| Step | Route |
|---|---|
| `cua_sandbox_create` 1280x720 with agent cursor, `cua_launch_app` (wrapper script with clean HOME) | tool |
| Splash: `cua_act` goal `Click the "Continue" button on the splash screen` (probe), then pixel click on Continue, Escape closes the second splash page | cua_act escalates, pixel + hotkey |
| Hover the Properties editor, `Ctrl+Space` to maximize it (small UI text becomes readable) | hotkey |
| Output tab (icon only), Resolution X `640`, Resolution Y `360`, Output path = temp folder | pixel click + `type_text` |
| `cua_locate "PNG"` confirms the file format reads PNG (it is the default) | OCR |
| Render tab, Render Engine dropdown: `cua_locate "Workbench"` finds the menu entry, pixel click | OCR + pixel |
| Render menu (pixel), then `cua_act` goal `Click the menu item "Render Image"` | cua_act (completes) |
| Render window: Image menu (pixel), then `cua_act` goal `Click the menu item "Save As..."` | cua_act (completes) |
| File browser: `T` hides the sidebar, type folder and `render.png`, `cua_act` goal `Click the "Save As Image" button` (probe), then pixel click | cua_act escalates, pixel |
| Informational: `cua_verify`, and a last `cua_act` probe on a numeric field | tool |

Blender needs to see the pointer on a widget before it accepts a click there, and the bridge's `click` moves and
clicks in one step. The script therefore moves the sandbox pointer first (`move_cursor` with `scope: "desktop"`, which
with a `sandbox` argument moves only the sandbox pointer) and clicks 250 ms later.

## Ground truth

`render.png` exists in the temp output folder, is a valid PNG, is exactly 640 x 360 and has more than 8 distinct
colours (a stdlib PNG decoder checks this). The script exits 0 only then. `cua_act` and `cua_verify` results are
printed but never used for pass/fail.

## Expected output (abridged)

    STEP Resolution X = 640  (pixel click/type)
    STEP Render Engine -> Workbench  (cua_locate (OCR) + pixel click)
         OCR confirms the Render Engine field now reads Workbench
    STEP Render > Render Image  (pixel click (menu) + cua_act item)
         cua_act probe -> completed after 2 step(s)
    ...
         render.png: {'width': 640, 'height': 360, 'bit_depth': 8, 'color_type': 6, ..., 'distinct_colors': 185}
    RESULT: PASS

Wall time about 70 to 80 s per run, of which roughly 17 s is the file browser step.

## What OCR sees in Blender

- Reads well: menu bar and menu items (except the first item of a menu with an icon, "Render Image" is read as
  "ender Image"), panel headers, most left-aligned labels, the maximized Properties editor, dropdown entries, file
  browser text.
- Misses: the values inside numeric fields ("1920 px"), right-aligned labels such as "Resolution X", white labels on
  coloured or mid-grey buttons ("Continue", "Save As Image", "Studio"), the "Back to Previous" button, icon-only tabs.
- `cua_act` therefore escalates (`escalate_system2`, candidate NONE) on those controls; on OCR-readable menu items it
  completes once the menu is open.
