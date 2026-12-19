# FreeCAD: 40x20x10 box with a 6 mm hole, exported as STL

Drives the real FreeCAD GUI (no Python console, no CLI export, no config
files, no D-Bus) through the Agent CUA MCP bridge inside a throwaway nested
Hyprland sandbox. Your desktop, cursor, focus and workspaces are untouched.

    python3 examples/freecad-box-stl/run.py [--keep] [--record out.mp4] [--name sc-freecad]

Stdlib only; it imports `McpClient` from `tests/e2e_benchmark.py`.

## Requirements

- FreeCAD 1.x at `/usr/bin/freecad`, `grim`, `ffmpeg` (only for `--record`)
- cua-driver with the Agent CUA plugin and a running Hyprland session
- Needs a 1280x720 sandbox (the default)

FreeCAD is launched from a wrapper script that only gives it a clean
HOME/XDG tree (so the first-run Welcome page appears and nothing of yours is
read) and turns accessibility off (see Findings).

## Goals given to the agent

1. cua_act: `Click the "FreeCAD Light" theme check box` (Welcome page)
2. Ctrl+N new document; native scroll on the workbench combo to select Part
3. Click the Cube toolbar icon; set Length 40, Width 20 in the property grid
   (Height already 10)
4. Click Cylinder; Radius 3, Height 12, Placement x 20, y 10, z -1
5. Select Cube + Cylinder, click Part > Boolean > Cut
6. Select Cut, Ctrl+E, type the file name and Return in the Export dialog

Only step 1 is a plain-language `cua_act` goal; the rest uses native
`run_steps` pixel clicks and keys (see Findings for why).

## Ground truth

The STL must exist and parse (binary or ASCII), have a 40x20x10 bounding box
(+-0.05 mm), a signed volume within 1% of 8000 - pi*3^2*10 = 7717 mm^3, and
vertex rings at radius 3 around the centre at two z levels.

## Expected output

About 34 s end to end. Ends with `GROUND TRUTH PASS` and exit 0, e.g.
`triangles 120, size [40, 20, 10], volume 7720`.

## Findings

- With accessibility on, FreeCAD hangs ("Application Not Responding") within
  about 30 s of AT-SPI reads/presses, so the run uses it with accessibility
  off and pixel input. Consequently `cua_act` has no element tree to use.
- Qt popups (menus, combo drop-downs, filename completer) make every later
  native input fail with `primary_target_busy` until the app is relaunched.
  The run avoids popups: scroll on the combo, keyboard shortcuts, and a single
  `type_text` of the bare file name plus Enter.
- Icon-only toolbar buttons, tree rows and the property grid are reachable
  only by pixel coordinates.
- The Welcome page "Done" button is off-screen at 1280x720; the run leaves it.
