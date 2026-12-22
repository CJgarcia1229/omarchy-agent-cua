# Real-world examples: what works, what needs fallbacks, what does not

Six end-to-end examples live in `examples/`. Run one with `omarchy-agent-cua example run <name>` (add `--record out.mp4`
to record it); `omarchy-agent-cua example list` shows them all. An example whose app is not installed prints
`skipped: <app> not installed` and exits 0. `python3 scripts/run_examples.py --reps 3` re-runs everything and rewrites
`benchmarks/real_world_examples.json`.

Every example checks its result against ground truth outside the tool (the exported file, the decoded PNG, the app's
own server log), never against the tool's own status. "Native input calls" counts, the same way in every example,
the individual tool calls that drive the app without `cua_act` (click, type_text, press_key, hotkey, and for the web
cases the page-driving browser calls); reads and waits do not count, and neither do the calls the tool makes itself
inside `cua_file_dialog`. The JSON key is still called `steps_needing_fallback`. All numbers: 3 runs per case, one machine
(`benchmarks/real_world_examples.json`, 2026-12-18 and 2026-12-19: blender-render, orca-slice-stl and three-errands were re-run on the 19th after the counting and the examples were corrected). That is thin evidence; read the medians as indicative.

| Case | App | Verdict | Passes/runs | Median s | Native input calls |
|---|---|---|---|---|---|
| `webapp-qa` | Chrome, local web app | works with fallbacks | 3/3 | 9.7 | 1 |
| `web-lookup` | Chrome, public websites | **flaky** | 2/3 | 53.7 | 2 |
| `freecad-box-stl` | FreeCAD 1.1 | works with fallbacks | 3/3 | 37.2 | 42 |
| `blender-render` | Blender 5.3 | works with fallbacks | 3/3 | 57.0 | 30 |
| `orca-slice-stl` | OrcaSlicer 2.5 | works with fallbacks | 3/3 | 95.2 | 2 |
| `three-errands` | Audacity + calculator + text editor | works with fallbacks | 3/3 | 35.8 | 46 |

## webapp-qa: smoke-test a local web app (Chrome, sandbox)

- **Goal:** test sign-up validation, settings and a list page, then write a findings report.
- **Works:** client-side validation, a duplicate username rejected by the server, settings toggles and a select, list add and delete. `cua_wait_for` handles the asynchronous server responses. The report names exactly one finding, the "Weekly digest" toggle that is posted as true but stored as false, and calls nothing else broken.
- **Ground truth:** the app's own request log and in-memory state (0 sign-up POSTs from client-side validation, a 422 for the duplicate, one settings POST with `weekly_digest=true` while the stored value is false).
- **Fallback:** one native call, reloading the settings page with `browser_navigate` to read the stored toggles back.
- **Limit:** the Chromium "Save password?" bubble cannot be dismissed.

## web-lookup: public websites (Chrome, sandbox): flaky

- **Goal:** use Wikipedia's and docs.python.org's own search boxes, open a result, follow a sidebar link and read the answers (Wayland: author and 2008 release; the `Path.glob` signature).
- **Result:** 2/3 runs in the latest batch; one run failed at about 150 s and the cause was not captured (public site and network timing are the likely cause; two follow-up runs passed at about 54 s but the recorded verdict stays flaky). The earlier trial passed 4/4 with a median of 65 s.
- **Ground truth:** facts read from the rendered pages are compared with one independent HTTP fetch of each page.
- **Fallbacks:** 2 native calls (a scroll and a `browser_navigate`). A consent/fundraising banner is handled by the opt-in `dismiss_overlays`.
- **Not shown in the demo video** because it is not reliable.

## freecad-box-stl: box with a hole, STL export (FreeCAD, sandbox)

- **Goal:** a 40x20x10 mm box with a 6 mm through-hole, exported as STL.
- **Works:** the welcome-page theme choice (`cua_act`), the export through `cua_file_dialog` (Qt `name_first` strategy), `cua_wait_for` and `cua_files_changed` for the output file.
- **Fallbacks:** 42 native input calls. FreeCAD's toolbars are icon-only (no label to target), the workbench selector is a combo list (the driver refuses input while a popup is open, so it is switched with a native scroll). FreeCAD deadlocks with AT-SPI active, so it runs without accessibility.
- **Ground truth:** the STL parses, its bounding box is 40.0 x 20.0 x 10.0 mm, 120 triangles, volume about 7720 mm^3 (expected 7717), ring vertices at radius 3 on both faces.
- **Honest summary:** it works, but it is scripted pixel input much more than it is plain-language goals.

## blender-render: render to PNG (Blender, real GUI)

- **Goal:** render with a 640x360 output size and save the PNG.
- **Works:** the Render > Render Image and Image > Save As menu items and the Save As Image button go through `cua_act` (with `hover_before_click`).
- **Fallbacks:** 30 native input calls (5 kinds of step: splash buttons, maximizing the Properties editor, tab icons, numeric fields, menu items and the Save As Image button; the earlier figure of 5 counted those kinds, not the calls). Blender has no accessibility tree, OCR reads only part of the UI, number fields and tab icons need pixel input, and `cua_act` escalated on the splash screen and on the resolution field.
- **Ground truth:** `render.png` decodes (stdlib decoder) as a valid PNG of exactly 640x360. The script exits 0 only if that holds.

## orca-slice-stl: slice to G-code (OrcaSlicer, sandbox, clean profile)

- **Goal:** get through the first-run wizard, import an STL, choose Generic Marlin and 0.20 mm Standard, slice, export G-code.
- **Works:** wizard pages, STL import and G-code export through `cua_file_dialog`.
- **Fallbacks:** 2 native input calls in the run logged on 2026-12-19 (the Ctrl+I hotkey that opens the import chooser, and one click in the process-profile popup list, which the driver cannot reach). In that run `cua_act` escalated or errored on several steps (SSL-prompt label, "Slice plate" twice, the profile combo) and then succeeded on a retry; the wizard pages went through `cua_act`. OrcaSlicer crashes under native Wayland, so it runs under X11/XWayland, and the agent cursor overlay is not drawn there.
- **No network:** OrcaSlicer is started under `unshare -rn` (a private network namespace with only a down loopback), so it cannot reach its update, SSL or cloud services; the example skips itself if `unshare -rn` is unavailable. Earlier runs (the 85.4 s figure) had network access and met an SSL-certificate prompt and sometimes an update dialog; neither appeared without network. Stealth mode is also chosen in the setup wizard, and no printer or device is configured, so nothing can be sent anywhere.
- **Ground truth:** the exported G-code has `layer_height = 0.2`, the expected print and printer settings ids, 100 layer changes, 7123 extrusion moves and a maximum Z of 20.
- **Not shown in the demo video** because the cursor overlay is not visible for this app and the run is 85 s.

## three-errands: three apps at once (Audacity, calculator, text editor)

- **Goal:** three agents, each in its own sandbox: export a 2 s 440 Hz tone as WAV, compute (12.99+7.50+21.00)*1.0825, write and save a three-line release note.
- **Works:** all three finish together. The tone file is mono, 44100 Hz, 88200 frames; the calculator display reads 44.912925; the saved note has the expected lines.
- **Fallbacks:** 46 native input calls (median of 3 runs). This example is mostly a native-input background and concurrency demo, not a plain-language GUI demo: in the run logged on 2026-12-19, `cua_act` escalated on the calculator sum, on the note and on Audacity's Generate menu, and only dismissed one first-run dialog. The calculator keypad glyphs are not read by OCR, so every key is a pixel click; Audacity's menus and fields and the omawrite editor and Save icon are pixel clicks and typing; the save itself goes through `cua_file_dialog`. The native path now runs only when `cua_act` did not return `completed` (and replaces, never appends to, text it may have typed), and every pass is judged on the files and the calculator display, not on `cua_act`'s report.
- **Non-disruption:** in the earlier 5-pass concurrent trial a watcher sampled the real desktop (`hyprctl` active window, monitors, clients) about every 100 ms (381 to 458 samples per pass) and recorded 0 violations: no change to the active window and no agent window on a visible workspace. A positive control with changed class filters did flag real windows, so the detector works. One real leak happened during development, when the GTK portal file chooser opened on the real desktop; it was fixed by pointing the activation environment at the sandbox and was not seen again. That fix has only been exercised by this example. This trial figure is not in `benchmarks/*.json`.

## On-screen claims in `assets/demo-legacy.mp4` and where they come from

| On screen | Source |
|---|---|
| "bug found: Weekly digest does not save" | webapp-qa ground truth above (report text and server log) |
| "3/3 runs, median 9.7 s" (webapp-qa) | `benchmarks/real_world_examples.json` |
| "STL: 40 x 20 x 10 mm", "3/3 runs, median 37.2 s", "42 native input calls" | ground truth above; `real_world_examples.json` |
| "PNG: 640 x 360", "3/3 runs, median 57.0 s", "30 native input calls" | ground truth above; `real_world_examples.json` |
| "tone WAV, 44.912925, note saved", "3/3 runs, median 35.8 s", "46 native input calls" | ground truth above; `real_world_examples.json` |
| "0 violations (5 trial passes, sampled ~10 per s)" | the earlier concurrent trial, described above (not in the JSON files) |
| "5 of 6 cases pass 3/3", "web-lookup flaky 2/3" | `real_world_examples.json` |
| "8 agents at once: 5/5 runs OK" | `benchmarks/final_scaling.json`, `concurrent8:hybrid` |
| "Chrome form: 0.60 s per cua_act (median of 5)" | `benchmarks/final_e2e.json`, `chrome:hybrid`, `act_elapsed_ms.median` = 596 ms |
| "Rejected input: error_indicated 5/5" | `benchmarks/final_e2e.json`, `neg_validation:hybrid` passed 5 of 5 |
| "SPED UP 4x / 3x, part cut" | the clip is sped up by that factor; cut parts are listed in `scripts/demo/compose_demo.py` |
| The opening shot and the coding terminal | a staged terminal session beside real sandboxed apps, labelled "Staged demo" |

The clips were recorded by `omarchy-agent-cua example run <name> --record`; the video is composed by
`scripts/demo/compose_demo.py` (and the GIFs cut with `scripts/demo/make_gifs.sh`).
