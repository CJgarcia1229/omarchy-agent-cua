# Security

This page covers Agent Desk, the current tool. The older driver-based version is described [further down](#older-version-omarchy-agent-cua).

## What Agent Desk protects, and what it does not

It keeps an agent **out of your way**: off your screen, mouse, keyboard, focus, windows and running browser. It is **not a sandbox for hostile software**. Apps on a desk run as your user, can read and write your files, and can use the network.

## How your session is kept apart

| Risk | What prevents it | Checked by |
|---|---|---|
| The tool sends input to your screen | It opens only the desk's own compositor socket. The path must lie inside the desk's folder, and the kernel must confirm that the process at the other end runs inside that desk's own process namespace | `tests/test_desk.py` (Isolation), `tests/desk_safety.py imposter` |
| An app on a desk reaches your session | Apps start inside [bubblewrap](https://github.com/containers/bubblewrap) with your session's Wayland, X11, D-Bus, sound and keyring sockets, and every other desk, removed from view. Of your devices only the GPU is passed through: no input devices, microphone or camera | `tests/desk_safety.py reach` |
| A page opens in your running browser | Browsers get a private profile. With `profile: "mine"` your real browser profile folders are hidden from the app | `tests/test_desk.py` (Mcp) |
| Secrets leak into apps | Apps get a short list of named environment variables (locale, PATH, GPU settings) and nothing else. `AGENT_DESK_PASS_ENV=A,B` lets named ones through | `tests/desk_safety.py reach` |
| Something is left running | Each desk is its own process namespace, so when it ends the kernel ends every process in it, including programs that detach themselves. It ends with the session that opened it, or if any process holding it together is killed, even by SIGKILL. Its name can be used again only when its last process has ended | `tests/desk_safety.py owner_killed keeper_killed both_killed server_exit` |
| The wrong process is killed | Signals are sent from inside the desk's own process namespace, where no other process exists. From outside, only the desk's keeper is signalled, through a handle that cannot point at a newer process with the same number | `tests/desk_safety.py names` |
| A key or mouse button stays pressed | Any interrupted gesture releases what it held and disconnects, and the next connection releases it again in case that was lost | `tests/desk_safety.py stalled` |
| The wrong control is clicked | Text must match a whole label: "Save" does not click "Save As", and two equal labels stop the batch, unless exactly one of them appeared with the step before | `tests/test_desk.py` (Finding, OneLabel), `tests/labels.py` |

[bubblewrap](https://github.com/containers/bubblewrap) is required. If it is missing, or your system does not allow it (some Ubuntu setups), a desk refuses to open and `agent-desk doctor` says what to do. There is no weaker fallback.

Known gap: desks share your network, and Linux ties *abstract* sockets to the network. A program that listens on one (a name without a file, such as an old-style X server's `@/tmp/.X11-unix/X0`) can be reached from a desk by an app that looks for it. Apps are pointed at their own screen and never look there by themselves.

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
