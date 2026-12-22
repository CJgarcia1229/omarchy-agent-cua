# Agent Desk

**Give your AI agent its own screen.** Claude Code, Codex or any MCP client can open and use real Linux desktop apps on a private, invisible desk. Your mouse, keyboard, windows and focus are never touched, because the agent is not on your screen at all.

[![Agents using real apps on their own desks](assets/demo-poster.png)](assets/demo.mp4)

```
You:    Make a 40 x 20 x 10 mm box with a 6 mm hole in FreeCAD and export it as an STL.
Agent:  desk_open  freecad
        desk_do    [new file, Part workbench, box 40/20/10, cylinder r=3, cut, export]
        Done: bracket.stl
```

## Install

```bash
git clone https://github.com/CJgarcia1229/omarchy-agent-cua ~/.local/share/agent-desk
~/.local/share/agent-desk/bin/agent-desk doctor   # checks this machine, prints what to install
~/.local/share/agent-desk/bin/agent-desk setup    # adds it to Claude Code and Codex
```

It needs Python 3 with NumPy and Pillow, Tesseract with English data, bubblewrap, dbus-daemon, libxkbcommon (nearly every Wayland desktop has the last two) and one of:

- **sway** (recommended). It runs completely headless, so your own desktop can be GNOME, KDE, Hyprland or X11, or there can be no desktop at all, as on a server over SSH. You do not log in to sway or change anything about your session.
- **Hyprland**, if you already run it. Desks are then nested on a hidden workspace and there is nothing extra to install.

No daemon, no root, no browser extension, no cloud service and no model of its own. Your agent does the thinking.

## What the agent gets

Four tools, about 1,000 tokens of definitions in total.

| Tool | What it does |
|---|---|
| `desk_open` | Opens an app, command or URL on a desk and returns a screenshot once it has finished loading |
| `desk_do` | Runs up to 60 mouse, keyboard, copy and wait steps in one call, then returns a screenshot |
| `desk_see` | Looks without acting: the whole screen, an enlarged region, or the visible text with coordinates |
| `desk_close` | Closes a desk and everything on it |

A batch looks like this:

```json
[{"key": "ctrl+shift+e"},
 {"type": "/tmp/out.png", "at": "File name", "clear": true},
 {"click": "Save"},
 {"wait_file": "/tmp/out.png"}]
```

### Why it is quick

Asking the model what to do next takes seconds. A click takes milliseconds. So the design is about needing fewer questions:

- **Batches that can see ahead.** A step can name text that is not on screen yet, such as a button in a dialog the previous step opens. It is looked up live and waited for.
- **No blind sleeping.** After every step the screen is watched until it reacts and then holds still. Whether an app is still working is read from the kernel, so this also holds on a machine that is busy with something else.
- **The reply to every batch includes the new screenshot** (unless the agent turns it off), so no call is spent on looking.
- **Reading happens while the model thinks,** and lines that did not change are never read twice.

### Why it works on any app

Input arrives as real pointer and key events from the desk's own compositor, and capture is the desk's own output. No accessibility tree is needed, so OpenGL apps like Blender, icon-only toolbars, native dropdown lists, right-click menus, file dialogs and old X11 apps all behave the same way.

### Why it reads well

Small models misclick and OCR misreads, so both are kept away from guessing:

- **Each line is read against its own background.** Selected rows, highlighted menu items, dark themes and coloured buttons read as well as black on white. On 300 labels in 12 styles that were never used for tuning, 278 (93%) can be clicked by their text and none led to a wrong click ([`tests/labels.py`](tests/labels.py), images included). For the rest the agent uses the position it sees in the screenshot.
- **`copy` returns exact text.** For a serial number or a price the agent selects and copies it through the desk's own clipboard, so `0O1lI` comes back as `0O1lI`. Your clipboard is not involved.

### When it is unsure, it stops

Text has to match a whole label, so "Save" does not click "Save As", and a serial number that is one digit off is not clicked at all. If the label is not there, or appears twice, the batch stops at that step, says which steps ran and what came close, and returns the screenshot. (If a dialog that the step before opened repeats a label, the one in the dialog is meant.) Mistyped steps are rejected before anything runs.

## Isolation

- The tool can only talk to a compositor that its own desk started. The kernel is asked who is on the other end before anything is sent.
- Apps run behind a wall: your session's display, D-Bus, sound and keyring sockets do not exist for them, nor do your input devices, microphone or camera.
- They get a private home folder and a short list of harmless environment variables, not your API keys or tokens. You can name extra variables to pass on in `AGENT_DESK_PASS_ENV`.
- Browsers get a private profile, so a page does not open in your own running browser.
- Each desk is one Linux process namespace. It closes with the session that opened it, even if that session is killed, and the kernel ends everything in it.

`profile` controls the home folder: `clean` (default, thrown away), `saved` (private but kept, for staying logged in) or `mine` (your real app settings, for when you ask for that).

**This is not a security sandbox.** Apps run as your user and can read your files and use the network. It keeps an agent out of your way; it does not contain a hostile program. [SECURITY.md](SECURITY.md) lists each guarantee and the test that checks it.

## Watch it work

```bash
agent-desk watch                  # live, read-only view of every desk in your browser, with the pointer and clicks drawn in
agent-desk record main-1a2b out.mp4
agent-desk list
agent-desk stop                   # close everything
```

## Results

A headless Claude Code session (Sonnet) got one goal in plain words and one MCP server, nothing else. A script then checked the file it produced. Median of 3 rounds with Agent Desk and of 4 with version 1.x of this project, a 92-tool bridge that drove apps through accessibility data:

| Goal | Time | Tool calls | Cost at API prices |
|---|---|---|---|
| FreeCAD: model a box with a hole, export an STL | **69 s** (was 131) | **17** (was 74) | **$0.18** (was $0.90) |
| Blender: render at 640x360, save a PNG | **29 s** (was 113) | **8** (was 42) | **$0.08** (was $0.52) |
| Audacity: make a 3 s 440 Hz tone, export a WAV | **34 s** (was 139) | **10** (was 69) | **$0.10** (was $0.82) |
| Chrome: smoke-test a sample web app with one planted bug, name the bug | **35 s** (was 65) | **11** (was 38) | **$0.11** (was $0.44) |

What to keep in mind:

- Both versions finished every task, so this shows speed and cost, not a better success rate. These are four short tasks and a handful of runs.
- One 8-core PC that was also doing other work. The new rounds started at a load of 5 to 8, the old ones at 12 to 21, which favours the new version a little. An almost identical build tested at a load of 4 to 42 also passed all 16 runs but took up to 179 s for FreeCAD.
- It has not been compared with other computer-use tools.

Every run is in [`benchmarks/agent_gui.json`](benchmarks/agent_gui.json), and you can repeat them with [`tests/agent/run.py`](tests/agent/run.py).

## Limits

- Linux only. Wayland tools are used inside the desk, but your own session can be anything.
- Text targets are found by OCR with English data. Other scripts need coordinates, which the agent reads from the screenshot. Typing works in any language.
- Icons have no text, so the agent clicks them by position. It is only as good at that as the model you use.
- Apps on a desk have no sound, microphone, camera or USB devices.
- Apps that need a hardware-accelerated window may be slower when your GPU is full. Browsers fall back to the CPU by themselves.

## Tests

```bash
python3 -m unittest discover -s tests       # no screen needed
python3 tests/desk_live.py                  # every gesture on a real browser, judged by the page's own event log
python3 tests/desk_safety.py                # kills, freezes and swaps things on real desks and checks what is left
python3 tests/labels.py                     # how well it reads 1050 labels in 36 styles
python3 tests/agent/run.py freecad blender  # a real agent with a one-sentence goal (uses your Claude account)
```

## Credits

Independent, unofficial, MIT licensed. Built on the wlroots virtual input and screencopy protocols, [sway](https://swaywm.org), [Hyprland](https://hypr.land) and [Tesseract](https://github.com/tesseract-ocr/tesseract). The older driver-based version, built on [Cua Driver](https://github.com/trycua/cua), is described in [docs/LEGACY.md](docs/LEGACY.md).
