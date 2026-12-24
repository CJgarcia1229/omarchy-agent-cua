# Agent Desk

**Give your AI agent its own screen.** Claude Code, Codex or any MCP client can open and use real Linux desktop apps on a private, invisible desk. Your mouse, keyboard, windows and focus are never touched, because the agent is not on your screen at all.

**The first time, your agent works a job out. After that it is one call.** Agent Desk remembers what was clicked and typed and does it again at machine speed with new values, checking every spot before it clicks.

[![Agents using real apps on their own desks](assets/demo-poster.png)](assets/demo.mp4)

```
You:    Make a 40 x 20 x 10 mm box with a 6 mm hole in FreeCAD and export it as an STL.
Agent:  desk_open  freecad
        desk_do    [new file, Part workbench, box 40/20/10, cylinder r=3, cut, export]
        desk_close remember "box with hole, export STL"
        Done: bracket.stl

You:    Now 60 x 30 x 12 with an 8 mm hole.                      (next week, in a new session)
Agent:  desk_open  replay "box with hole, export STL" with 60, 30, 12, r=4
        Done: plate.stl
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
| `desk_open` | Opens an app, command or URL on a desk and returns a screenshot once it has finished loading. Or does a remembered job again |
| `desk_do` | Runs up to 200 mouse, keyboard, copy and wait steps in one call, then returns a screenshot |
| `desk_see` | Looks without acting: the whole screen, an enlarged region, or the visible text with coordinates |
| `desk_close` | Closes a desk and everything on it, and remembers the job if asked to |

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
- **Fewer reasons to come back.** `snap` takes a picture halfway through a batch, `optional` handles a dialog that may or may not appear, `repeat` goes round until a text shows or nothing is left, and `like` clicks whatever looks like a part of the last screenshot, for icons without a name.
- **No blind sleeping.** After every step the screen is watched until it reacts and then holds still. Whether an app is still working is read from the kernel, so this also holds on a machine that is busy with something else.
- **The reply to every batch includes the new screenshot** (unless the agent turns it off), so no call is spent on looking.
- **Reading happens while the model thinks,** and lines that did not change are never read twice.

How quick are the hands themselves? In [`tests/reflex.py`](tests/reflex.py) a button jumps to a random place each time it is hit, and Chrome keeps the time. The engine has to find it by its text, and hits it 257 to 361 times a minute, 137 to 216 ms after it moved (medians of three rounds of 100 hits on a busy PC, none missed, all in [`benchmarks/reflex.json`](benchmarks/reflex.json)). **No model takes part in that test**: it is the time that every step costs on top of the model's thinking.

### Jobs it has done before

When a job may come up again, the agent closes the desk with `remember`. What was done is stored on your machine: the steps, small pictures of the places that were clicked, and the values that were typed. The next session sees the name of the job and the list of its values, and needs a single call to do it again with others.

A replay does not click blindly. Before anything goes in, the window must be the same one, and the control must look the way it did and have the same things around it. A button that moved is found where it is now. If something is different, the replay stops at that step, says why, and the agent carries on from there with the screen in front of it.

- Text that could not be read on the screen, such as a password, is not stored. The agent has to give it each time.
- It goes by what can be seen, without a model watching. Do not have jobs remembered that delete, send or buy something in a list that changes by itself.
- In a browser only jobs that stay on pages of your own machine (`localhost`) are remembered. Nothing is remembered from desks with your own settings or logins.
- `agent-desk jobs` lists what is remembered, `agent-desk forget "name"` deletes it.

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
agent-desk jobs                   # what agents have remembered here
agent-desk forget "name"
```

## Results

A headless Claude Code session (Sonnet) got one goal in plain words and one MCP server, nothing else. A script then checked the file it produced. "Again" is a new session that knows nothing of the first one and gets the same goal with other values, such as another box and another hole. Median of 11 rounds, and of 4 with version 1.x of this project, a 92-tool bridge that drove apps through accessibility data. The time is the whole wait, from the request to the answer, including the model and starting the app. Cost is at API prices.

| Goal | Version 1.x | The first time | Again, with other values |
|---|---|---|---|
| FreeCAD: model a box with a hole, export an STL | 131 s, 74 calls, $0.90 | 45 s, 10 calls, $0.11 | **22 s, 1 call, $0.05** |
| Blender: render at a given size, save a PNG | 113 s, 42 calls, $0.52 | 40 s, 6 calls, $0.07 | **16 s, 1 call, $0.05** |
| Audacity: make a 440 Hz tone, export a WAV | 139 s, 69 calls, $0.82 | 32 s, 6 calls, $0.07 | **17 s, 1 call, $0.05** |
| Chrome: smoke-test a sample web app with one planted bug, name the bug | 65 s, 38 calls, $0.44 | 33 s, 7 calls, $0.10 | **23 s, 2 calls, $0.07** |

What to keep in mind:

- These are four short tasks on one 8-core PC that was busy with other work all the time (load 8 to 24 when the rounds of the new version started, 12 to 21 for the old one). They show speed and cost. Both versions finish such tasks.
- The 11 rounds were made with four builds shortly before this one. Since then the check before each click only became stricter. 36 of 36 replays, run from a script without a model, went through after that. Over all 24 rounds made while it was being built, 184 of 189 runs passed. The other 5 were the web task: the agent found the right bug each time, but the check reads only the end of the answer and did not find it there. 68 of 72 repeats in the three apps needed no more than one call. In the rest the agent did not use what was remembered, or had to put something right.
- It is not always this quick. One first run in FreeCAD took 149 s, and one 181 s while three jobs ran at once, because the agent did the whole job a second time to have it remembered more neatly.
- A repeat saves the most when the job is the same with other values. The web task gains less, because the agent still has to judge what it sees.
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
python3 tests/reflex.py                     # how soon it hits a button that jumps around, without a model
python3 tests/speed.py                      # the four jobs above from a script, without a model
python3 tests/agent/run.py freecad --twice  # a real agent with a one-sentence goal, then a new one with other values (uses your Claude account)
```

## Credits

Independent, unofficial, MIT licensed. Built on the wlroots virtual input and screencopy protocols, [sway](https://swaywm.org), [Hyprland](https://hypr.land) and [Tesseract](https://github.com/tesseract-ocr/tesseract). The older driver-based version, built on [Cua Driver](https://github.com/trycua/cua), is described in [docs/LEGACY.md](docs/LEGACY.md).
