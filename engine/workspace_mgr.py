"""
Isolated multi-agent workspace & Tier-2 GPU nested Hyprland sandbox manager
for Omarchy Linux + Hyprland + cua-driver.

Architecture:
  - Tier 1 (Silent Named Workspaces): Launches apps on Hyprland named workspaces
    (`name:cua-<slot> silent`) using Hyprland Lua dispatch (`hl.dsp.exec_cmd`).
    Named workspaces get negative IDs so Omarchy's top bar skips them and they
    never collide with physical monitor workspace blocks or steal focus/cursor.
  - Tier 2 (Private GPU Nested Hyprland Sandboxes): Boots an isolated nested
    Hyprland compositor on `HEADLESS-1` (60Hz offscreen rendering) with its own
    D-Bus session, AT-SPI bus, XWayland server, and private Wayland + X11
    cua-driver daemons. Unlocks 100% toolkit coverage (Qt6 typing, Electron,
    Chromium, XWayland, right-click) and unlimited parallel agents.
"""

from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import time
from pathlib import Path
from typing import Any

from .config import (
    CACHE_DIR,
    STATE_DIR,
    ConfigSecurityError,
    load_config,
    sanitize_slug,
)
from .decision_models import DecisionRouter
from .telemetry import update_runtime_snapshot

CUA_BIN = shutil.which("cua-driver") or "/usr/bin/cua-driver"
PLUGIN_SO = "/usr/lib/cua/hyprland/cua-hyprland-plugin.so"
MAIN_SOCKET = Path.home() / ".cache/cua-driver/cua-driver.sock"
SANDBOX_STATE_DIR = STATE_DIR / "sandboxes"
# Short user-scoped runtime root (<=24 chars) to stay under sockaddr_un 107B limit
SB_RT_ROOT = Path(f"/tmp/c{os.getuid()}")


def lua_quote(s: str) -> str:
    escaped = (
        s.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "")
    )
    return f'"{escaped}"'


def pid_alive(pid: int | None) -> bool:
    if not pid or int(pid) <= 0:
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def hydrate_desktop_env() -> None:
    """Populate Hyprland/Wayland env when invoked from headless systemd/MCP contexts."""
    rt = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    os.environ.setdefault("XDG_RUNTIME_DIR", rt)
    if not os.environ.get("WAYLAND_DISPLAY"):
        wls = sorted(p for p in glob.glob(f"{rt}/wayland-*") if not p.endswith(".lock"))
        if wls:
            os.environ["WAYLAND_DISPLAY"] = os.path.basename(wls[0])
    if not os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
        hypr_root = Path(rt) / "hypr"
        if hypr_root.is_dir():
            sigs = sorted(
                (p for p in hypr_root.iterdir() if p.is_dir() and (p / ".socket.sock").exists()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            if sigs:
                os.environ["HYPRLAND_INSTANCE_SIGNATURE"] = sigs[0].name


def _run_json(cmd: list[str], env: dict[str, str] | None = None, timeout: float = 10.0) -> Any:
    res = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=timeout)
    if res.returncode != 0:
        raise RuntimeError(f"Command failed ({res.returncode}): {cmd[0]}: {res.stderr.strip() or res.stdout.strip()}")
    return json.loads(res.stdout)


def hypr_json(args: list[str], env: dict[str, str] | None = None) -> Any:
    return _run_json(["hyprctl", "-j", *args], env=env)


def cua_call(tool: str, payload: dict[str, Any] | None = None, *, socket_path: Path | None = None, env: dict[str, str] | None = None) -> Any:
    sock = socket_path or MAIN_SOCKET
    cmd = [CUA_BIN, "call", "--socket", str(sock), tool]
    if payload is not None:
        cmd.append(json.dumps(payload))
    return _run_json(cmd, env=env, timeout=12.0)


def ensure_main_daemon() -> bool:
    """Verify the user cua-driver socket is online, starting the systemd unit if installed."""
    if MAIN_SOCKET.exists():
        try:
            cua_call("health_report", {})
            return True
        except Exception:
            pass
    subprocess.run(["systemctl", "--user", "start", "cua-driver.service"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(30):
        if MAIN_SOCKET.exists():
            try:
                cua_call("health_report", {})
                return True
            except Exception:
                pass
        time.sleep(0.1)
    return False


def restart_main_daemon() -> bool:
    subprocess.run(["systemctl", "--user", "restart", "cua-driver.service"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(40):
        if MAIN_SOCKET.exists():
            try:
                cua_call("health_report", {})
                return True
            except Exception:
                pass
        time.sleep(0.1)
    return False


def _ensure_private_rt_root() -> None:
    if SB_RT_ROOT.is_symlink():
        raise ConfigSecurityError(f"Refusing symlink sandbox runtime root: {SB_RT_ROOT}")
    if SB_RT_ROOT.exists():
        st = os.lstat(SB_RT_ROOT)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            raise ConfigSecurityError(f"Sandbox runtime root not owned by current user: {SB_RT_ROOT}")
        os.chmod(SB_RT_ROOT, 0o700)
    else:
        SB_RT_ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(SB_RT_ROOT, 0o700)


def sandbox_meta_path(name: str) -> Path:
    return SANDBOX_STATE_DIR / f"{sanitize_slug(name, 'sb')}.json"


def sandbox_env(meta: dict[str, Any], backend: str = "wayland") -> dict[str, str]:
    env = dict(os.environ)
    env["XDG_RUNTIME_DIR"] = str(meta["runtime_dir"])
    env["WAYLAND_DISPLAY"] = str(meta["wayland_display"])
    env["HYPRLAND_INSTANCE_SIGNATURE"] = str(meta["hypr_sig"])
    env["DBUS_SESSION_BUS_ADDRESS"] = str(meta["dbus_address"])
    env["XDG_SESSION_TYPE"] = "wayland"
    env["XDG_CURRENT_DESKTOP"] = "Hyprland"
    env["CUA_DRIVER_FAST_PATH"] = "on"
    env["QT_ACCESSIBILITY"] = "1"
    env["QT_LINUX_ACCESSIBILITY_ALWAYS_ON"] = "1"
    env["ACCESSIBILITY_ENABLED"] = "1"
    env["GTK_A11Y"] = "atspi"
    if meta.get("display"):
        env["DISPLAY"] = str(meta["display"])
    if meta.get("xauthority"):
        env["XAUTHORITY"] = str(meta["xauthority"])
    if backend == "x11":
        env["CUA_DRIVER_RS_ENABLE_WAYLAND"] = "0"
        env.pop("WAYLAND_DISPLAY", None)
    else:
        env["CUA_DRIVER_RS_ENABLE_WAYLAND"] = "1"
    return env


def _kill_pid_tree(pid: int | None, pgid: int | None = None) -> None:
    targets: list[tuple[str, int]] = []
    if pgid and int(pgid) > 1 and int(pgid) != os.getpgrp():
        targets.append(("pgid", int(pgid)))
    elif pid and int(pid) > 1 and int(pid) != os.getpid():
        targets.append(("pid", int(pid)))

    for sig in (signal.SIGTERM, signal.SIGKILL):
        any_alive = False
        for kind, num in targets:
            try:
                if kind == "pgid":
                    os.killpg(num, sig)
                else:
                    os.kill(num, sig)
                any_alive = True
            except ProcessLookupError:
                pass
            except PermissionError:
                pass
        if not any_alive:
            break
        time.sleep(0.25 if sig == signal.SIGTERM else 0.05)


def cleanup_sandbox_meta(meta: dict[str, Any], meta_file: Path | None = None) -> None:
    for key in ("wl_daemon_pid", "x11_daemon_pid"):
        if pid_alive(meta.get(key)):
            _kill_pid_tree(meta.get(key))
    _kill_pid_tree(meta.get("hypr_pid"), meta.get("pgid"))
    rt = meta.get("runtime_dir")
    if rt and str(rt).startswith(str(SB_RT_ROOT) + "/"):
        shutil.rmtree(rt, ignore_errors=True)
    if meta_file and meta_file.exists():
        try:
            meta_file.unlink()
        except OSError:
            pass


def load_sandbox(name: str) -> dict[str, Any] | None:
    p = sandbox_meta_path(name)
    if not p.is_file() or p.is_symlink():
        return None
    try:
        meta = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None
    if pid_alive(meta.get("hypr_pid")) and Path(meta.get("wl_socket", "")).exists():
        return meta
    cleanup_sandbox_meta(meta, p)
    return None


def list_sandboxes(*, prune_dead: bool = True) -> list[dict[str, Any]]:
    if not SANDBOX_STATE_DIR.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for p in sorted(SANDBOX_STATE_DIR.glob("*.json")):
        if p.is_symlink():
            continue
        try:
            meta = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        alive = pid_alive(meta.get("hypr_pid")) and Path(meta.get("wl_socket", "")).exists()
        if alive:
            out.append(meta)
        elif prune_dead:
            cleanup_sandbox_meta(meta, p)
    return out


def create_sandbox(name: str, *, width: int = 1280, height: int = 800, show_cursor: bool = False) -> dict[str, Any]:
    hydrate_desktop_env()
    slug = sanitize_slug(name, "sb")
    existing = load_sandbox(slug)
    if existing:
        existing["reused"] = True
        publish_telemetry_snapshot()
        return existing

    width = max(320, min(3840, int(width)))
    height = max(240, min(2160, int(height)))

    SANDBOX_STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    _ensure_private_rt_root()

    short_id = hashlib.sha256(f"{slug}-{time.time_ns()}-{os.getpid()}".encode()).hexdigest()[:4]
    rt_dir = SB_RT_ROOT / short_id
    shutil.rmtree(rt_dir, ignore_errors=True)
    rt_dir.mkdir(mode=0o700, parents=True)

    main_rt = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    main_wl = os.environ.get("WAYLAND_DISPLAY", "wayland-1")
    parent_wl_path = Path(main_rt) / main_wl
    if not parent_wl_path.exists():
        raise RuntimeError(f"Parent Wayland socket not found at {parent_wl_path}")
    os.symlink(parent_wl_path, rt_dir / "parent-wl")

    cfg_path = rt_dir / "hypr.lua"
    plugin_block = ""
    if Path(PLUGIN_SO).exists():
        plugin_block = (
            f'hl.plugin.load("{PLUGIN_SO}")\n'
            'hl.config({ plugin = { cua = { enabled = true } } })\n'
        )
    cfg_path.write_text(
        f"""hl.config({{
  general = {{ gaps_in = 0, gaps_out = 0, border_size = 1, layout = "dwindle" }},
  animations = {{ enabled = false }},
  decoration = {{ blur = {{ enabled = false }}, shadow = {{ enabled = false }} }},
  misc = {{ disable_hyprland_logo = true, disable_splash_rendering = true, force_default_wallpaper = 0 }},
  cursor = {{ inactive_timeout = 0.25 }},
  ecosystem = {{ no_update_news = true, no_donation_nag = true }},
  xwayland = {{ enabled = true }},
}})
hl.monitor({{ output = "HEADLESS-1", mode = "{width}x{height}@60", position = "0x0", scale = 1 }})
hl.monitor({{ output = "WAYLAND-1", disabled = true }})
{plugin_block}""",
        encoding="utf-8",
    )

    launcher = rt_dir / "launch.sh"
    launcher.write_text(
        f"""#!/usr/bin/env bash
set -euo pipefail
exec setsid dbus-run-session -- bash -c '
  export XDG_RUNTIME_DIR="{rt_dir}"
  export WAYLAND_DISPLAY="parent-wl"
  unset DISPLAY HYPRLAND_INSTANCE_SIGNATURE SWAYSOCK I3SOCK XAUTHORITY
  export HYPRLAND_NO_SD_VARS=1
  export HYPRLAND_NO_SD_NOTIFY=1
  export HYPRLAND_NO_SD_TARGET=1
  export HYPRLAND_NO_CRASHREPORTER=1
  export XDG_SESSION_TYPE=wayland
  export XDG_CURRENT_DESKTOP=Hyprland
  export QT_ACCESSIBILITY=1
  export QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1
  export ACCESSIBILITY_ENABLED=1
  export GTK_A11Y=atspi
  echo "$DBUS_SESSION_BUS_ADDRESS" > "{rt_dir}/dbus.addr"
  /usr/lib/at-spi-bus-launcher --launch-immediately >/dev/null 2>&1 &
  ATSPI_PID=$!
  echo "$$" > "{rt_dir}/hypr.pid"
  ps -o pgid= -p "$$" | tr -d " " > "{rt_dir}/hypr.pgid"
  trap "kill $ATSPI_PID 2>/dev/null || true" EXIT
  exec Hyprland --config "{cfg_path}" > "{rt_dir}/hypr.log" 2>&1
'
""",
        encoding="utf-8",
    )
    os.chmod(launcher, 0o700)

    ws_name = f"name:cua-sb-{slug}"
    subprocess.check_call(
        [
            "hyprctl",
            "dispatch",
            f'hl.dsp.exec_cmd({lua_quote("exec " + str(launcher))}, {{ workspace = {lua_quote(ws_name + " silent")} }})',
        ],
        stdout=subprocess.DEVNULL,
    )

    sig = wl_sock_name = dbus_addr = None
    hypr_pid = pgid = 0
    for _ in range(240):
        wls = [os.path.basename(p) for p in glob.glob(f"{rt_dir}/wayland-*") if not p.endswith(".lock")]
        sigs = [os.path.basename(p) for p in glob.glob(f"{rt_dir}/hypr/*") if os.path.isdir(p)]
        if wls and sigs and (rt_dir / "dbus.addr").exists() and (rt_dir / "hypr.pid").exists():
            wl_sock_name = sorted(wls)[0]
            sig = sorted(sigs)[0]
            dbus_addr = (rt_dir / "dbus.addr").read_text(encoding="utf-8").strip()
            hypr_pid = int((rt_dir / "hypr.pid").read_text(encoding="utf-8").strip())
            pgid = int((rt_dir / "hypr.pgid").read_text(encoding="utf-8").strip()) if (rt_dir / "hypr.pgid").exists() else hypr_pid
            if dbus_addr:
                break
        time.sleep(0.03)

    if not (sig and wl_sock_name and dbus_addr and hypr_pid):
        log_tail = (rt_dir / "hypr.log").read_text(encoding="utf-8", errors="ignore")[-1200:] if (rt_dir / "hypr.log").exists() else ""
        shutil.rmtree(rt_dir, ignore_errors=True)
        raise RuntimeError(f"Sandbox '{slug}' failed to start.\n{log_tail}")

    base_meta: dict[str, Any] = {
        "name": slug,
        "host_workspace": ws_name,
        "runtime_dir": str(rt_dir),
        "wayland_display": wl_sock_name,
        "hypr_sig": sig,
        "dbus_address": dbus_addr,
        "hypr_pid": hypr_pid,
        "pgid": pgid,
        "width": width,
        "height": height,
        "show_cursor": bool(show_cursor),
        "created_at": round(time.time(), 2),
    }

    senv = sandbox_env(base_meta, "wayland")
    for _ in range(30):
        r = subprocess.run(["hyprctl", "output", "create", "headless", "HEADLESS-1"], env=senv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if r.returncode == 0:
            break
        time.sleep(0.05)
    for _ in range(25):
        try:
            if any(m.get("name") == "HEADLESS-1" for m in hypr_json(["monitors"], env=senv)):
                break
        except Exception:
            pass
        time.sleep(0.04)

    # Probe sandbox XWayland DISPLAY / XAUTHORITY
    child_env_file = rt_dir / "child.env"
    subprocess.run(
        ["hyprctl", "dispatch", f'hl.dsp.exec_cmd({lua_quote(f"exec sh -c \"env > {child_env_file}\"")})'],
        env=senv,
        check=True,
        stdout=subprocess.DEVNULL,
    )
    for _ in range(80):
        if child_env_file.exists() and child_env_file.stat().st_size > 0:
            break
        time.sleep(0.03)
    if child_env_file.exists():
        for line in child_env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("DISPLAY="):
                base_meta["display"] = line.split("=", 1)[1]
            elif line.startswith("XAUTHORITY="):
                base_meta["xauthority"] = line.split("=", 1)[1]

    cursor_flags = (
        ["--cursor-reduced-motion", "off", "--glide-ms", "120", "--dwell-ms", "20"]
        if show_cursor
        else ["--no-overlay", "--glide-ms", "0", "--dwell-ms", "0", "--cursor-reduced-motion", "on"]
    )

    # Start sandbox Wayland cua-driver daemon
    wl_sock = rt_dir / "cua-wl.sock"
    wl_pidf = rt_dir / "cua-wl.pid"
    wl_env = sandbox_env(base_meta, "wayland")
    with open(rt_dir / "cua-wl.log", "w", encoding="utf-8") as wl_log:
        wl_proc = subprocess.Popen(
            [CUA_BIN, "serve", *cursor_flags, "--socket", str(wl_sock), "--pid-file", str(wl_pidf)],
            env=wl_env,
            stdout=wl_log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    for _ in range(150):
        if wl_sock.exists():
            break
        time.sleep(0.03)
    if not wl_sock.exists():
        cleanup_sandbox_meta(base_meta)
        raise RuntimeError(f"Sandbox '{slug}' Wayland cua-driver daemon failed to start.")
    base_meta["wl_socket"] = str(wl_sock)
    base_meta["wl_daemon_pid"] = wl_proc.pid

    # Start sandbox X11 cua-driver daemon if XWayland DISPLAY is present
    if base_meta.get("display"):
        x11_sock = rt_dir / "cua-x11.sock"
        x11_pidf = rt_dir / "cua-x11.pid"
        x11_env = sandbox_env(base_meta, "x11")
        with open(rt_dir / "cua-x11.log", "w", encoding="utf-8") as x11_log:
            x11_proc = subprocess.Popen(
                [CUA_BIN, "serve", "--no-overlay", "--glide-ms", "0", "--dwell-ms", "0", "--cursor-reduced-motion", "on", "--socket", str(x11_sock), "--pid-file", str(x11_pidf)],
                env=x11_env,
                stdout=x11_log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        for _ in range(120):
            if x11_sock.exists():
                break
            time.sleep(0.03)
        if x11_sock.exists():
            base_meta["x11_socket"] = str(x11_sock)
            base_meta["x11_daemon_pid"] = x11_proc.pid

    subprocess.run(["hyprctl", "dismissnotify", "-1"], env=senv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    meta_p = sandbox_meta_path(slug)
    meta_p.write_text(json.dumps(base_meta, indent=2), encoding="utf-8")
    os.chmod(meta_p, 0o600)
    base_meta["reused"] = False
    publish_telemetry_snapshot()
    return base_meta


def destroy_sandbox(name: str) -> dict[str, Any]:
    slug = sanitize_slug(name, "sb")
    p = sandbox_meta_path(slug)
    if not p.exists():
        publish_telemetry_snapshot()
        return {"ok": True, "name": slug, "status": "not_found"}
    try:
        meta = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        meta = {}
    cleanup_sandbox_meta(meta, p)
    publish_telemetry_snapshot()
    return {"ok": True, "name": slug, "status": "destroyed"}


def focus_sandbox_workspace(name: str, workspace: str | int = "1") -> dict[str, Any]:
    meta = load_sandbox(name)
    if not meta:
        raise RuntimeError(f"Sandbox '{name}' is not running.")
    ws_str = str(workspace).strip()
    if not re.match(r"^(?:[1-9][0-9]?|name:[a-z0-9._-]{1,32})$", ws_str):
        raise ConfigSecurityError(f"Invalid sandbox workspace target: {ws_str!r}")
    senv = sandbox_env(meta, "wayland")
    subprocess.run(
        ["hyprctl", "dispatch", f"hl.dsp.focus({{ workspace = {lua_quote(ws_str)} }})"],
        env=senv,
        check=True,
        stdout=subprocess.DEVNULL,
    )
    return {"ok": True, "sandbox": meta["name"], "workspace": ws_str}


def resolve_desktop_command(app_name: str) -> str:
    """Resolve an executable name or .desktop identifier safely."""
    app_name = app_name.strip()
    if not app_name:
        raise ValueError("app command is required")
    first = shlex.split(app_name)[0]
    if shutil.which(first) or Path(first).exists():
        return app_name
    search_dirs = [
        Path.home() / ".local/share/applications",
        Path("/usr/local/share/applications"),
        Path("/usr/share/applications"),
    ]
    needle = app_name.lower()
    for d in search_dirs:
        if not d.is_dir():
            continue
        for df in d.glob("*.desktop"):
            stem = df.stem.lower()
            try:
                text = df.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            name_m = re.search(r"^Name=(.+)$", text, re.MULTILINE)
            dname = name_m.group(1).strip().lower() if name_m else ""
            if needle in (stem, dname) or stem.endswith(f".{needle}"):
                exec_m = re.search(r"^Exec=(.+)$", text, re.MULTILINE)
                if exec_m:
                    cleaned = re.sub(r"%[fFuUdDnNickvm]", "", exec_m.group(1)).strip()
                    if cleaned:
                        return cleaned
    return app_name


def launch_isolated_app(
    app: str,
    *,
    slot: str = "agent",
    sandbox: str | None = None,
    workspace: str | None = None,
    wait_sec: float = 8.0,
) -> dict[str, Any]:
    """Launch an app silently on a Tier-1 named workspace or inside a Tier-2 sandbox."""
    hydrate_desktop_env()
    cmd_str = resolve_desktop_command(app)

    if sandbox:
        meta = load_sandbox(sandbox) or create_sandbox(sandbox)
        senv = sandbox_env(meta, "wayland")
        before = {c.get("address") for c in hypr_json(["clients"], env=senv)}
        target_ws = str(workspace or "1").strip()
        if not re.match(r"^(?:[1-9][0-9]?|name:[a-z0-9._-]{1,32})$", target_ws):
            target_ws = "1"
        subprocess.check_call(
            [
                "hyprctl",
                "dispatch",
                f'hl.dsp.exec_cmd({lua_quote("exec " + cmd_str)}, {{ workspace = {lua_quote(target_ws)} }})',
            ],
            env=senv,
            stdout=subprocess.DEVNULL,
        )
        new_client = None
        deadline = time.monotonic() + max(1.0, float(wait_sec))
        while time.monotonic() < deadline:
            for c in hypr_json(["clients"], env=senv):
                if c.get("address") not in before:
                    new_client = c
                    break
            if new_client:
                break
            time.sleep(0.035)
        publish_telemetry_snapshot()
        return {
            "ok": new_client is not None,
            "tier": "tier2-sandbox",
            "sandbox": meta["name"],
            "workspace": target_ws,
            "pid": new_client.get("pid") if new_client else None,
            "address": new_client.get("address") if new_client else None,
            "class": new_client.get("class") if new_client else None,
            "title": new_client.get("title") if new_client else None,
            "xwayland": bool(new_client.get("xwayland")) if new_client else False,
            "recommended_backend": "x11" if (new_client and new_client.get("xwayland")) else "wayland",
        }

    # Tier 1: Main Hyprland silent named workspace
    clean_slot = sanitize_slug(slot, "agent")
    ws_name = f"name:cua-{clean_slot}"
    before = {c.get("address") for c in hypr_json(["clients"])}
    subprocess.check_call(
        [
            "hyprctl",
            "dispatch",
            f'hl.dsp.exec_cmd({lua_quote("exec " + cmd_str)}, {{ workspace = {lua_quote(ws_name + " silent")} }})',
        ],
        stdout=subprocess.DEVNULL,
    )
    new_client = None
    deadline = time.monotonic() + max(1.0, float(wait_sec))
    target_ws_short = f"cua-{clean_slot}"
    while time.monotonic() < deadline:
        for c in hypr_json(["clients"]):
            ws_cur = (c.get("workspace") or {}).get("name") or ""
            if c.get("address") not in before and ws_cur == target_ws_short:
                new_client = c
                break
        if new_client:
            break
        time.sleep(0.035)

    win_id = None
    if new_client and ensure_main_daemon():
        try:
            lw = cua_call("list_windows", {})
            for w in lw.get("windows") or []:
                if int(w.get("pid") or -1) == int(new_client.get("pid") or -2):
                    win_id = w.get("window_id")
                    break
        except Exception:
            pass

    publish_telemetry_snapshot()
    return {
        "ok": new_client is not None,
        "tier": "tier1-silent",
        "workspace": ws_name,
        "slot": clean_slot,
        "pid": new_client.get("pid") if new_client else None,
        "window_id": win_id,
        "address": new_client.get("address") if new_client else None,
        "class": new_client.get("class") if new_client else None,
        "title": new_client.get("title") if new_client else None,
        "xwayland": bool(new_client.get("xwayland")) if new_client else False,
    }


def list_agent_workspaces() -> list[dict[str, Any]]:
    hydrate_desktop_env()
    try:
        clients = hypr_json(["clients"])
    except Exception:
        return []
    grouped: dict[str, dict[str, Any]] = {}
    for c in clients:
        ws = (c.get("workspace") or {}).get("name") or ""
        if ws.startswith("cua-") and not ws.startswith("cua-sb-"):
            entry = grouped.setdefault(
                ws,
                {"name": ws, "full_name": f"name:{ws}", "slot": ws[4:], "windows": 0, "apps": []},
            )
            entry["windows"] += 1
            cls = str(c.get("class") or "window")[:28]
            if cls not in entry["apps"] and len(entry["apps"]) < 4:
                entry["apps"].append(cls)
    return sorted(grouped.values(), key=lambda x: x["name"])


def close_agent_workspace(slot_or_name: str) -> dict[str, Any]:
    hydrate_desktop_env()
    raw = (slot_or_name or "").strip()
    if raw.startswith("name:"):
        raw = raw[5:]
    if raw.startswith("cua-"):
        raw = raw[4:]
    slug = sanitize_slug(raw, "")
    if not slug:
        raise ConfigSecurityError("Invalid workspace slot.")
    target_ws = f"cua-{slug}"
    closed = 0
    terminated_pids: set[int] = set()
    for c in hypr_json(["clients"]):
        ws = (c.get("workspace") or {}).get("name") or ""
        if ws != target_ws:
            continue
        pid = int(c.get("pid") or 0)
        if pid > 1 and pid != os.getpid() and pid not in terminated_pids and pid_alive(pid):
            try:
                os.kill(pid, signal.SIGTERM)
                terminated_pids.add(pid)
                closed += 1
                continue
            except OSError:
                pass
        addr = c.get("address") or ""
        if re.match(r"^0x[0-9a-fA-F]+$", addr):
            subprocess.run(
                ["hyprctl", "dispatch", f'hl.dsp.window.close({lua_quote("address:" + addr)})'],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            closed += 1
    if closed:
        time.sleep(0.035)
    publish_telemetry_snapshot()
    return {"ok": True, "workspace": f"name:{target_ws}", "closed_windows": closed}


def peek_agent_workspace(workspace_name: str) -> dict[str, Any]:
    """
    Deliberately switch the user's focus to an agent workspace (ONLY invoked
    when the user explicitly clicks 'Peek' in the bar widget or runs CLI peek).
    Strictly restricted to cua-* / cua-sb-* named workspaces.
    """
    hydrate_desktop_env()
    raw = (workspace_name or "").strip()
    if raw.startswith("name:"):
        raw = raw[5:]
    if not re.match(r"^cua-(?:sb-)?[a-z0-9][a-z0-9._-]{0,31}$", raw):
        raise ConfigSecurityError(f"Refusing to peek non-agent workspace: {workspace_name!r}")
    ws_full = f"name:{raw}"
    subprocess.check_call(
        ["hyprctl", "dispatch", f"hl.dsp.focus({{ workspace = {lua_quote(ws_full)} }})"],
        stdout=subprocess.DEVNULL,
    )
    return {"ok": True, "workspace": ws_full}


def reap_sessions() -> dict[str, Any]:
    hydrate_desktop_env()
    if not ensure_main_daemon():
        return {"ok": False, "ended": 0, "error": "cua-driver daemon offline"}
    ended = 0
    try:
        ls = cua_call("list_sessions", {})
        for s in ls.get("sessions") or []:
            sid = s.get("session") or s.get("session_id") or s.get("id")
            if sid:
                try:
                    cua_call("end_session", {"session": sid})
                    ended += 1
                except Exception:
                    pass
    except Exception as exc:
        return {"ok": False, "ended": ended, "error": str(exc)}
    publish_telemetry_snapshot()
    return {"ok": True, "ended": ended}


def emergency_stop_all() -> dict[str, Any]:
    """
    Emergency stop: close all Tier-1 agent workspaces, destroy all Tier-2 sandboxes,
    and reap all CUA sessions. Never touches any user workspace or user window.
    """
    closed_ws = 0
    for ws in list_agent_workspaces():
        res = close_agent_workspace(ws["slot"])
        closed_ws += int(res.get("closed_windows") or 0)
    destroyed_sb = 0
    for sb in list_sandboxes(prune_dead=True):
        destroy_sandbox(sb["name"])
        destroyed_sb += 1
    reaped = reap_sessions()
    publish_telemetry_snapshot()
    return {
        "ok": True,
        "closed_windows": closed_ws,
        "destroyed_sandboxes": destroyed_sb,
        "reaped_sessions": int(reaped.get("ended") or 0),
    }


def collect_status(router: DecisionRouter | None = None) -> dict[str, Any]:
    hydrate_desktop_env()
    daemon_online = False
    driver_version = ""
    plugin_ready = False
    protocol_version = 0
    total_dispatches = 0
    lanes: list[dict[str, Any]] = []
    active_sessions = 0

    if MAIN_SOCKET.exists():
        try:
            hr = cua_call("health_report", {"include": ["binary_version"]})
            daemon_online = True
            driver_version = str(hr.get("driver_version") or (hr.get("build") or {}).get("version") or "")
            ls = cua_call("list_sessions", {})
            active_sessions = len(ls.get("sessions") or [])
        except Exception:
            daemon_online = False

    try:
        plugin = hypr_json(["cua:status"])
        if isinstance(plugin, dict):
            plugin_ready = bool(plugin.get("configured") and (plugin.get("abi") or {}).get("match", False))
            inp = plugin.get("input") or {}
            protocol_version = int(inp.get("protocol") or 0)
            total_dispatches = int(inp.get("dispatches") or 0)
            for idx, lane in enumerate(inp.get("lanes") or []):
                lanes.append(
                    {
                        "id": int(lane.get("lane", idx)),
                        "seat": f"Cua-Agent-{idx + 1}",
                        "reserved": bool(lane.get("reserved")),
                        "lease_active": bool(lane.get("lease_active")),
                        "dispatches": int(lane.get("dispatches") or 0),
                    }
                )
    except Exception:
        pass

    workspaces = list_agent_workspaces()
    sandboxes = [
        {
            "name": sb["name"],
            "host_workspace": sb.get("host_workspace", f"name:cua-sb-{sb['name']}"),
            "width": sb.get("width", 1280),
            "height": sb.get("height", 800),
            "has_x11": bool(sb.get("x11_socket")),
        }
        for sb in list_sandboxes(prune_dead=True)
    ]

    r = router or DecisionRouter()
    dstatus = r.status()

    return {
        "daemon": {
            "online": daemon_online,
            "plugin_ready": plugin_ready,
            "driver_version": driver_version,
            "protocol_version": protocol_version,
            "total_dispatches": total_dispatches,
            "lanes": lanes,
            "active_sessions": active_sessions,
        },
        "workspaces": workspaces,
        "sandboxes": sandboxes,
        "decider": dstatus,
    }


def publish_telemetry_snapshot(router: DecisionRouter | None = None) -> dict[str, Any]:
    st = collect_status(router)
    dec = st["decider"]
    backends_avail = {k: bool(v.get("available")) for k, v in (dec.get("backends") or {}).items()}
    return update_runtime_snapshot(
        daemon=st["daemon"],
        workspaces=st["workspaces"],
        sandboxes=st["sandboxes"],
        decider_meta={
            "mode": dec.get("mode", "hybrid"),
            "active_backend": dec.get("active_primary", "local-heuristic"),
            "active_model": dec.get("active_model", ""),
            "backends_available": backends_avail,
        },
    )
