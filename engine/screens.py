"""
Private screens a desk can live on.

  sway      Fully headless. Nothing appears on any monitor or in the user's compositor, so it runs under any desktop
            (GNOME, KDE, Hyprland, X11), over SSH and in CI. Preferred when `sway` is installed.
  hyprland  Nested Hyprland on a hidden workspace. Needs a running Hyprland session, nothing extra to install.

Both hand back the same small surface: runtime dir, Wayland socket, run a script, list windows, focus a window.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import time
from pathlib import Path
from typing import Any

from . import hypr_ipc
from .config import sanitize_slug
from .workspace_mgr import (
    SANDBOX_STATE_DIR,
    SB_RT_ROOT,
    _ensure_private_rt_root,
    _write_meta,
    boot_desk,
    destroy_sandbox,
    load_sandbox,
    lua_quote,
    private_bus_config,
    sandbox_env,
    sandbox_meta_path,
)

# The desk's compositor and apps get the user's environment minus anything pointing at the real session and minus
# credentials: an app on a desk has no business with the agent's API keys.
_DROP = re.compile(r"^(WAYLAND_|DISPLAY$|XAUTHORITY$|SWAYSOCK$|I3SOCK$|HYPRLAND_|DBUS_|XDG_RUNTIME_DIR$|XDG_SESSION_|XDG_SEAT|XDG_VTNR|XDG_CURRENT_DESKTOP$|DESKTOP_|CLAUDE|ANTHROPIC|OPENAI|CODEX|GEMINI|AWS_|GITHUB_|GH_)|(TOKEN|SECRET|PASSWORD|API_KEY|PRIVATE_KEY)", re.I)


def clean_environ() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not _DROP.search(k)}


def sway_binary() -> str | None:
    p = os.environ.get("AGENT_DESK_SWAY") or shutil.which("sway")
    return p if p and os.access(p, os.X_OK) else None


def available() -> list[str]:
    out = []
    if sway_binary() and shutil.which("dbus-run-session"):
        out.append("sway")
    if shutil.which("Hyprland") and Path(f"/run/user/{os.getuid()}/hypr").is_dir():
        out.append("hyprland")
    return out


def reserve(name: str) -> str:
    """Claim a desk name for this process. Two sessions asking for the same name must never share or kill a desk."""
    slug = sanitize_slug(name, "desk")
    if load_sandbox(slug):  # also clears a dead one
        raise RuntimeError(f"The desk name '{slug}' is in use by another session. Pick another name.")
    SANDBOX_STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = SANDBOX_STATE_DIR / f"{slug}.lock"
    for _ in range(2):
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            return slug
        except FileExistsError:
            try:
                owner = int(lock.read_text() or 0)
                os.kill(owner, 0) if owner else time.sleep(0.05)
                if owner:
                    break
            except (ProcessLookupError, ValueError, FileNotFoundError):
                lock.unlink(missing_ok=True)
            except PermissionError:
                break
    raise RuntimeError(f"The desk name '{slug}' is in use by another session. Pick another name.")


def release(name: str) -> None:
    (SANDBOX_STATE_DIR / f"{name}.lock").unlink(missing_ok=True)


def boot(name: str, *, width: int, height: int) -> "Screen":
    want = os.environ.get("AGENT_DESK_SCREEN", "").strip().lower()
    have = available()
    if want and want not in have:
        raise RuntimeError(f"AGENT_DESK_SCREEN={want} is not available here (available: {', '.join(have) or 'none'})")
    kind = want or (have[0] if have else "")
    if not kind:
        raise RuntimeError("No private screen is available. Install the `sway` package (it runs hidden; your desktop does not change), or run inside Hyprland.")
    slug = reserve(name)
    try:
        return (SwayScreen if kind == "sway" else HyprScreen)(slug, width, height)
    except BaseException:
        release(slug)
        raise


class Screen:
    kind = ""
    name: str
    meta: dict[str, Any]

    @property
    def rt(self) -> Path:
        return Path(self.meta["runtime_dir"])

    @property
    def wayland_socket(self) -> Path:
        return self.rt / self.meta["wayland_display"]

    def close(self) -> None:
        destroy_sandbox(self.name)
        release(self.name)


class HyprScreen(Screen):
    kind = "hyprland"
    last_error = ""

    def __init__(self, name: str, width: int, height: int):
        self.meta = boot_desk(name, width=width, height=height)
        self.name = self.meta["name"]
        self._sock = hypr_ipc.sandbox_socket_path(self.meta)

    def app_env(self) -> dict[str, str]:
        full = sandbox_env(self.meta, "wayland")
        keys = ("XDG_RUNTIME_DIR", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS", "XDG_SESSION_TYPE", "XDG_CURRENT_DESKTOP", "HYPRLAND_INSTANCE_SIGNATURE", "DISPLAY", "XAUTHORITY")
        return {k: full[k] for k in keys if full.get(k)}

    def run(self, script: Path) -> None:
        hypr_ipc.dispatch(self._sock, f"hl.dsp.exec_cmd({lua_quote('exec ' + str(script))})")

    def windows(self) -> list[dict[str, Any]]:
        try:
            cs = hypr_ipc.request_json(self._sock, "clients")
        except (hypr_ipc.HyprIPCError, ValueError):
            return []
        for c in cs:
            # A dialog larger than the screen would have its buttons out of reach.
            (x, y), (w, h) = c.get("at") or (0, 0), c.get("size") or (0, 0)
            sw, sh = int(self.meta["width"]), int(self.meta["height"])
            if c.get("floating") and (x < 0 or y < 0 or x + w > sw or y + h > sh):
                nw, nh, win = min(w, sw), min(h, sh), lua_quote("address:" + c["address"])
                for call in ([f"resize({{ x = {nw}, y = {nh}, window = {win} }})"] if (nw, nh) != (w, h) else []) + [f"move({{ x = {(sw - nw) // 2}, y = {(sh - nh) // 2}, window = {win} }})"]:
                    try:
                        hypr_ipc.dispatch(self._sock, f"hl.dsp.window.{call}")
                    except hypr_ipc.HyprIPCError as exc:
                        self.last_error = str(exc)
        return [{"id": c["address"], "title": c.get("title") or "", "app": c.get("class") or "", "pid": int(c.get("pid") or 0)} for c in cs if c.get("mapped", True)]

    def focus(self, win: str) -> None:
        hypr_ipc.dispatch(self._sock, f"hl.dsp.focus({{ window = {lua_quote('address:' + win)} }})")


class SwayScreen(Screen):
    kind = "sway"

    def __init__(self, name: str, width: int, height: int):
        self.name = name
        _ensure_private_rt_root()
        rt = SB_RT_ROOT / hashlib.sha256(f"{name}{time.time_ns()}{os.getpid()}".encode()).hexdigest()[:4]
        shutil.rmtree(rt, ignore_errors=True)
        rt.mkdir(mode=0o700, parents=True)
        (rt / "sway.conf").write_text(
            f"output HEADLESS-1 resolution {width}x{height} position 0 0\n"
            "output * background #202020 solid_color\n"
            "default_border none\ndefault_floating_border none\nfocus_follows_mouse no\nfocus_on_window_activation focus\n"
            # No dialog may be larger than the screen, or its buttons could never be reached.
            f"floating_maximum_size {width} x {height}\nxwayland enable\n"
            f"exec printenv DISPLAY > {rt}/display\n"
        )
        meta_file = sandbox_meta_path(self.name)
        # The watchdog sits outside the compositor's process group: a desk must not outlive the session that opened
        # it, even if that session is SIGKILLed.
        (rt / "boot.sh").write_text(
            f"""#!/bin/bash
echo $$ > {rt}/pgid
( exec setsid bash -c 'while kill -0 {os.getpid()} 2>/dev/null; do sleep 2; done; [ -d {rt} ] || exit 0; kill -TERM -- -'$$' 2>/dev/null; sleep 2; kill -KILL -- -'$$' 2>/dev/null; rm -rf {rt}; rm -f {meta_file}' ) >/dev/null 2>&1 &
exec dbus-run-session --config-file={private_bus_config(rt)} -- bash -c 'echo "$DBUS_SESSION_BUS_ADDRESS" > {rt}/bus; echo $$ > {rt}/pid; exec "$0" -c {rt}/sway.conf --unsupported-gpu > {rt}/sway.log 2>&1' "{sway_binary()}"
"""
        )
        env = {**clean_environ(), "XDG_RUNTIME_DIR": str(rt), "WLR_BACKENDS": "headless", "WLR_LIBINPUT_NO_DEVICES": "1", "XDG_SESSION_TYPE": "wayland", "XDG_CURRENT_DESKTOP": "sway"}
        t0 = time.monotonic()
        for soft in (False, True):
            if soft:
                env["WLR_RENDERER"] = "pixman"  # no usable GPU: draw on the CPU
            proc = subprocess.Popen(["bash", str(rt / "boot.sh")], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            end = time.monotonic() + 8
            wl = ipc = None
            while time.monotonic() < end and proc.poll() is None:
                wl = next((p for p in sorted(rt.glob("wayland-*")) if p.suffix != ".lock"), None)
                ipc = next(iter(rt.glob("sway-ipc*.sock")), None)
                if wl and ipc and (rt / "pid").exists() and (rt / "bus").exists():
                    break
                time.sleep(0.005)
            else:
                wl = None
            if wl:
                break
            _kill_group(proc.pid)
            log = (rt / "sway.log").read_text(errors="replace")[-800:] if (rt / "sway.log").exists() else ""
            for p in (*rt.glob("wayland-*"), *rt.glob("sway-ipc*")):
                p.unlink(missing_ok=True)
        else:
            shutil.rmtree(rt, ignore_errors=True)
            raise RuntimeError(f"The private sway screen did not start.\n{log}")
        self._ipc = str(ipc)
        self.meta = {
            "name": self.name, "compositor": "sway", "driverless": True, "runtime_dir": str(rt), "wayland_display": wl.name, "hypr_sig": "",
            "dbus_address": (rt / "bus").read_text().strip(), "hypr_pid": int((rt / "pid").read_text()), "pgid": proc.pid, "width": width, "height": height,
            "owner_pid": os.getpid(), "created_at": round(time.time(), 2), "timings_ms": {"total": round((time.monotonic() - t0) * 1000, 1)},
        }
        self._proc = proc
        _write_meta(self.meta)

    def _msg(self, kind: int, body: str = "") -> Any:
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(3)
            s.connect(self._ipc)
            b = body.encode()
            s.sendall(b"i3-ipc" + struct.pack("<II", len(b), kind) + b)
            buf = b""
            while len(buf) < 14 or len(buf) < 14 + struct.unpack_from("<I", buf, 6)[0]:
                chunk = s.recv(262144)
                if not chunk:
                    raise OSError("sway closed the connection")
                buf += chunk
            return json.loads(buf[14:])

    def app_env(self) -> dict[str, str]:
        env = {"XDG_RUNTIME_DIR": str(self.rt), "WAYLAND_DISPLAY": self.meta["wayland_display"], "DBUS_SESSION_BUS_ADDRESS": self.meta["dbus_address"], "XDG_SESSION_TYPE": "wayland", "XDG_CURRENT_DESKTOP": "sway"}
        try:
            env["DISPLAY"] = (self.rt / "display").read_text().strip()
        except OSError:
            pass
        return {k: v for k, v in env.items() if v}

    def run(self, script: Path) -> None:
        r = self._msg(0, f"exec {script}")
        if not (r and r[0].get("success")):
            raise RuntimeError(f"sway refused to start the app: {r}")

    def windows(self) -> list[dict[str, Any]]:
        try:
            tree = self._msg(4)
        except (OSError, ValueError):
            return []
        out, todo = [], [tree]
        while todo:
            n = todo.pop()
            todo += n.get("nodes", []) + n.get("floating_nodes", [])
            if n.get("pid"):
                out.append({"id": str(n["id"]), "title": n.get("name") or "", "app": n.get("app_id") or (n.get("window_properties") or {}).get("class") or "", "pid": int(n["pid"])})
        return sorted(out, key=lambda c: int(c["id"]))

    def focus(self, win: str) -> None:
        self._msg(0, f"[con_id={int(win)}] focus")

    def close(self) -> None:
        super().close()
        try:
            self._proc.wait(3)
        except subprocess.TimeoutExpired:
            _kill_group(self._proc.pid)


def _kill_group(pgid: int) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pgid, sig)
        except OSError:
            return
        time.sleep(0.3)
