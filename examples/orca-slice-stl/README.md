# Slice an STL in OrcaSlicer through Agent CUA

Use case: "import this STL, pick a generic printer and the 0.2 mm standard quality profile,
slice it, and export the G-code to the given folder", done in the real OrcaSlicer GUI
(wxWidgets, custom-drawn panels, OpenGL viewport) by an agent that only talks to the MCP bridge.

`run.py` does the whole thing end to end (stdlib only; it reuses `McpClient` from `tests/e2e_benchmark.py`).

```
python3 examples/orca-slice-stl/run.py                       # run, clean up afterwards
python3 examples/orca-slice-stl/run.py --keep                # leave sandbox + temp dir up
python3 examples/orca-slice-stl/run.py --record clip.mp4     # record the sandbox output (1280 px wide)
```

## Requirements

- Agent CUA bridge working (`cua_status`), Hyprland with the sandbox plugin, `grim` + `ffmpeg` for `--record`.
- OrcaSlicer (tested with 2.5.x AppImage, `squashfs-root/AppRun`). Point `ORCA_BIN` at the binary/AppRun, or
  have an `orca-slicer` launcher on `PATH` whose last line is `exec <binary> ...` (the script then uses that binary).
- No network login, no printer: the script uses a throw-away `HOME`, `XDG_*` dirs and OrcaSlicer `--datadir`,
  starts in an empty work directory (so file dialogs never show real files) and never opens the Device tab.

## What the script does

Sandbox: 1700x1400 (OrcaSlicer's setup wizard window is 1640x1320 and does not fit in 1280x720).
OrcaSlicer is forced to X11 (`GDK_BACKEND=x11`, `backend: "x11"`); its native Wayland mode crashes in the nested compositor.

Goals given to `cua_act` (window title in brackets):

| Step | Goal |
|---|---|
| SSL prompt | `Click "Yes"` (cua_act escalates; native click fallback) |
| wizard | `Click the "Get Started" button` |
| wizard | `Select "North America" in the region list, then click "Next"` |
| wizard | `Click the "Marlin" printer tile, then click "Next"` (Custom Printer > Marlin = Generic Marlin Printer) |
| wizard | `Click "Next"` (filament selection, defaults) |
| wizard | `Check the "Enable Stealth Mode." checkbox, then click "Next"` (disables cloud) |
| wizard | `Click "Finish" without installing any plug-in` |
| update popup | `Click "Cancel" to decline the update` |
| import | native `hotkey ctrl+i`, then `type_text` of the STL path + `press_key return` in the GTK chooser |
| profile | `Click the process profile dropdown showing "0.08mm Extra Fine @MyMarlin"`, then native click on `0.20mm Standard @MyMarlin` in the popup |
| slice | `Click the "Slice plate" button` (up to 4 goal variants, then native click) |
| export | `Click "Export G-code file"`, then `type_text` of the output path + `press_key return` in the save dialog |

## Ground truth (independent of the tool)

The exported `.gcode` must exist, be > 10 kB, and contain `; layer_height = 0.2`, a print profile starting with
`0.20mm Standard`, 98..102 `;LAYER_CHANGE` markers, > 1000 extrusion moves (`G1 ... E`) and a max `;Z:` of 20.

## Expected output

`RESULT: PASS in ~110s`, with a printed line such as
`calibration_cube_0.2mm.gcode: ~292000 bytes, 100 layers, 7123 extrusion moves, layer_height=0.2, profile=0.20mm Standard @MyMarlin, printer=MyMarlin 0.4 nozzle`,
and a list of the native-tool fallbacks that were needed.

## What the tool can and cannot see in OrcaSlicer

- No AT-SPI tree at all (`get_window_state` returns a single `window` element, `degraded: x11_property_fallback_partial`).
  Everything is OCR + pixel clicks via `cua_act`'s `run_steps_pixel_click` route.
- `cua_act` reliably handles the wizard (labels found by OCR, two-step goals work) but is flaky on toolbar buttons
  ("Slice plate" escalates in most runs) and cannot find the "Yes" button of the SSL prompt.
- Popup menus and drop-down lists are separate X11 windows; `cua_act` targeting them fails with
  `foreground_unavailable`, so those clicks use `click` with `coordinate_frame: "desktop"`.
- The agent cursor overlay does not render for X11/XWayland targets (cursor state `position: null`), so recordings
  of this case show the app changing but no gliding agent cursor.
