# Three errands at once, while you keep working

Three agents run **at the same time** through the Agent CUA MCP bridge, each with its own bridge process and its
own private nested Hyprland sandbox, the way three separate agents would. Meanwhile the script samples your real
desktop every 100 ms and fails if any agent window ever becomes the active window or appears on a visible workspace.

| Errand | App | Goal given to the agent | Ground truth |
|---|---|---|---|
| A | Audacity (clean temp config, first-run dialogs included) | "generate a 2-second 440 Hz sine tone and export it as WAV to the given folder" (Generate > Tone, File > Export Audio) | WAV file, 2.00 s, dominant frequency 440 Hz by zero-crossing count (stdlib `wave`) |
| B | omacalc | "work out the monthly cost of 3 subscriptions at 12.99, 7.50 and 21.00 including 8.25% tax" (real keypad buttons) | the display, read from a screenshot of the sandbox output with tesseract, equals 44.912925 |
| C | omawrite (clean temp HOME/XDG) | "write a three-line release note with a title, then save it as release-notes.md in the given folder" | the saved file's non-empty lines equal the title plus the three lines |

Each errand first tries `cua_act` with its real goal (the script prints and records what happened), then falls back
to native tools where `cua_act` cannot do the step. See "Findings" below; the script prints the fallbacks it used.

## Run it

```
python3 examples/three-errands/run.py                 # concurrent run
python3 examples/three-errands/run.py --sequential    # the three one after another
python3 examples/three-errands/run.py --compare       # both, and print the two wall times
python3 examples/three-errands/run.py --record out.mp4  # side-by-side clip of the three sandboxes
python3 examples/three-errands/run.py --keep          # leave sandboxes and temp dir up
```

Requirements: Omarchy with the Agent CUA bridge (`bin/omarchy-cua-mcp`), `audacity`, `omacalc`, `omawrite`,
`hyprctl`, `busctl`, `grim`, `ffmpeg`, `tesseract`. Python stdlib only. All app state lives in a temp dir under
`/tmp` that is removed at the end; sandboxes are destroyed at the end (not with `--keep`).

## Expected output

Per-step timings for each errand, then a report like

```
=== concurrent pass: wall 43.5s ===
  A Audacity tone -> WAV     PASS  43.5s  {'duration_s': 2.0, 'freq_hz': 439.75, ...}
  B omacalc subscriptions    PASS  20.1s  {'display': '44.912925', 'expected': 44.912925}
  C omawrite release note    PASS  14.0s  {'lines': [...]}
  non-disruption: 428 samples (every 100 ms), 0 agent-window violations, ...
RESULT: PASS
```

and exit code 0 (1 on any failed ground truth or any non-disruption violation).

## Findings (what needed workarounds)

* **omacalc**: no accessibility tree; OCR of the keypad misses the glyphs. `cua_act` escalates, and on a shorter
  goal it clicked the wrong key and still reported `completed`. The script clicks real buttons by pixel instead.
* **omawrite**: `cua_act` refuses to type without an exposed field. Its Save button opens the desktop file chooser
  through xdg-desktop-portal. Inside a sandbox the portal backend is started with the MAIN desktop's environment,
  so the dialog opens on the user's real desktop and takes focus. The script points the sandbox bus's activation
  environment at the sandbox (`busctl UpdateActivationEnvironment`) before launching the app.
* **Audacity**: no AT-SPI tree and OCR does not read its menus. Under native Wayland its popup menus open but cannot
  be operated (input is addressed to the toplevel surface, popups ignore it), so the script launches it with
  `GDK_BACKEND=x11 GDK_SCALE=1` and uses the x11 backend, where menus work.
* Sandbox names longer than 24 characters are silently truncated by the bridge, so later calls that use the full
  name find no windows.
