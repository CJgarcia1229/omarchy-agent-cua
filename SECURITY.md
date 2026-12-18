# Security Model & Threat Boundaries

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
