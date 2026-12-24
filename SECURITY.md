# Security

This page covers Agent Desk, the current tool. The older driver-based version is described [further down](#older-version-omarchy-agent-cua).

## What Agent Desk protects, and what it does not

It keeps an agent **out of your way**: off your screen, mouse, keyboard, focus, windows and running browser. It is **not a sandbox for hostile software**. Apps on a desk run as your user, can read and write your files, and can use the network.

## How your session is kept apart

| Risk | What prevents it | Checked by |
|---|---|---|
| The tool sends input to your screen | It opens only the desk's own compositor socket. The path must lie inside the desk's folder, and the kernel must confirm that the process at the other end runs inside that desk's own process namespace | `tests/test_desk.py` (Isolation), `tests/desk_safety.py imposter` |
| An app on a desk reaches your session | Apps start inside [bubblewrap](https://github.com/containers/bubblewrap) with your session's Wayland, X11, D-Bus, sound and keyring sockets, and every other desk, removed from view. Of your devices only the GPU is passed through: no input devices, microphone or camera | `tests/desk_safety.py reach` |
| An app finds your X server, or another desk's, by a name on the network | X programs try an *abstract* socket (a name without a file) before anything else. On Linux 6.12 or later the kernel (Landlock) refuses every abstract socket made outside of the desk. Where that is not possible, `desk_open` and `agent-desk doctor` say so. Shared memory is kept per desk as well | `tests/desk_safety.py strangers` |
| Opening a desk removes the files of one that is still in use | Each desk's folder holds a lock that its owner and its keeper keep for as long as either lives. Leftovers are removed only if that lock is free and no process works for the desk, also if its record is damaged or two sessions keep their state in different folders | `tests/desk_safety.py neighbours` |
| A remembered job clicks something else than it did before | Before any click, key, text, drag or scroll goes in, the window must be the one it was: the same app and title for keys and text, the same app and title or size for a place that is compared. The control must look as it did and have the same things around it: the same word on a button in another dialog is not enough. A label with a new value in it, such as a file name, must read exactly so. If an optional dialog that came last time stays away, input that counted on it is not sent. In each case the replay stops there and the agent takes over | `tests/test_desk.py` (Replay, Memory) |
| A remembered job keeps a secret | Jobs are kept only when the agent asks for it, never from desks with your own settings or logins, and from a browser only if its own history shows that it never left the pages served by this machine, with no gap in it and no second window. Private windows are switched off on a desk. Typed text is kept only if nearly all of it could be read on the screen before Enter was pressed, so not what a password field hid. Files are readable by you alone. `agent-desk jobs` lists them, `agent-desk forget` deletes one | `tests/test_desk.py` (Memory), `tests/desk_safety.py wanderer` |
| Text from a screen gives orders to a later session | The list of remembered jobs is part of a tool's description. It shows the name the agent chose, field labels cut to three words, and values only if they are a number, one word or a file name | `tests/test_desk.py` (Memory) |
| A page opens in your running browser | Browsers get a private profile. With `profile: "mine"` your real browser profile folders are hidden from the app | `tests/test_desk.py` (Mcp) |
| Secrets leak into apps | Apps get a short list of named environment variables (locale, PATH, GPU settings) and nothing else. `AGENT_DESK_PASS_ENV=A,B` lets named ones through | `tests/desk_safety.py reach` |
| Something is left running | Each desk is its own process namespace, so when it ends the kernel ends every process in it, including programs that detach themselves. It ends with the session that opened it, or if any process holding it together is killed, even by SIGKILL. Its name can be used again only when its last process has ended | `tests/desk_safety.py owner_killed keeper_killed both_killed server_exit` |
| The wrong process is killed | Signals are sent from inside the desk's own process namespace, where no other process exists. From outside, only the desk's keeper is signalled, through a handle that cannot point at a newer process with the same number | `tests/desk_safety.py names` |
| A key or mouse button stays pressed | Any interrupted gesture releases what it held and disconnects, and the next connection releases it again in case that was lost | `tests/desk_safety.py stalled` |
| The wrong control is clicked | Text must match a whole label: "Save" does not click "Save As", and two equal labels stop the batch, unless exactly one of them appeared with the step before | `tests/test_desk.py` (Finding, OneLabel), `tests/labels.py` |

[bubblewrap](https://github.com/containers/bubblewrap) is required. If it is missing, or your system does not allow it (some Ubuntu setups), a desk refuses to open and `agent-desk doctor` says what to do. There is no weaker fallback.

Known gaps:

- On Linux before 6.12, or with Landlock switched off, abstract sockets of your session and of other desks can be reached from a desk. Desks use display numbers of their own, which keeps well-behaved apps apart, but nothing enforces it.
- Desks share your network, so an app on a desk can reach whatever listens on `localhost`.
- A remembered job contains small pictures of the places it clicked, window titles, and typed text that was visible on the screen. Do not have a job remembered if that is private.
- What a replay compares is the window and about 260 x 120 pixels around each click. Something that changed elsewhere on the screen does not stop it. Hovering is not checked, as it puts nothing in.
- The last look and the input are a few milliseconds apart. What changes in exactly that moment is not seen. While the pointer arrives, a change may be missed as well if the word is hard to read, sits at the edge of the area that is compared (30 px above and below, 240 px to the sides) or only gains or loses a space. So a job that deletes, sends or buys something in a list that refreshes by itself should not be remembered.
- Reading the screen cannot tell one space from two. If the file `report final.pdf` is missing and `report  final.pdf` is there, a replay takes the second for the first.
- `wait_file` is done when the file has content, has stopped changing and no program on the desk is writing to it. If another program opens the same file again later, it cannot know.

The live view (`agent-desk watch`) listens on 127.0.0.1 only, needs the random key in its address, and cannot send input.

Text on a desk's screen is untrusted input to your agent, exactly like a web page it reads. Agent Desk does not filter it.

---

# Older version (omarchy-agent-cua)

`omarchy-agent-cua` runs inside your user desktop session (Omarchy shell plugin +
local `cua-driver` MCP bridge). The architecture enforces strict defense-in-depth
invariants so autonomous agents stay fast, isolated, and safe.

## 1. Desktop Isolation & Non-Disruption

- **Main desktop foreground block**: The MCP bridge hard-blocks `bring_to_front`,
  `escalate_session`, and `delivery_mode="foreground"` against the user's main
  Hyprland compositor. Agents cannot steal your cursor, keyboard focus, active
  window, or workspace layout.
- **Tier-1 silent named workspaces**: App launches on the main desktop are
  intercepted into hidden Hyprland named workspaces (`name:cua-<slot> silent`).
- **Tier-2 isolated compositors**: Nested Hyprland sandboxes run with private
  `dbus-run-session`, private AT-SPI bus, private XWayland, and user-private
  runtime directories (`/tmp/c<uid>/<4hex>`, mode `0700`, symlink-refused)
  with `HYPRLAND_NO_SD_VARS=1` so they never touch your systemd session
  environment.

## 2. Secret & Credential Hygiene

- **No secrets in config or telemetry**: `save_config()` strips credential fields
  before atomic `0600` writes. `telemetry.json` records only operational metrics
  (lane states, anonymized action kinds, backend names, and latency numbers)—never
  API keys, typed text, OCR text, screenshots, or URLs.
- **Hardened secret files**: `read_secret_file()` refuses symlinks, non-regular
  files, files not owned by your UID, and any file with group/other permission
  bits set (must be `0600` or `0400`).
- **Endpoint SSRF / plaintext guard**: `validate_endpoint_url()` permits `https://`
  and loopback-only `http://` (`127.0.0.1`, `localhost`, `[::1]`) by default,
  rejecting embedded credentials, `file://`, and plaintext non-loopback HTTP unless
  explicitly enabled via `allow_insecure_http=true`.

## 3. Omarchy Shell Plugin Safety

- **Zero AutoText sinks**: Every plugin text element uses `PlainText.qml`
  (`textFormat: Text.PlainText`). Dynamic strings sent to shared Omarchy tooltips
  are neutralized through `TextSanitizer.js`.
- **Zero shell interpolation**: `BarWidget.qml` invokes `bin/plugin-helper.py`
  strictly via explicit argv arrays and stdin JSON with a 64 KiB cap and a strict
  command allowlist.
- **Zero symlinks**: Validated via `omarchy plugin validate` and automated CI tests.

## Reporting a Vulnerability

Please open a private security advisory on GitHub or report issues without
attaching personal logs, screenshots, or API keys.
