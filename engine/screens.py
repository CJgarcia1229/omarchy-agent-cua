"""
Private screens a desk can live on.

  sway      Fully headless. Nothing appears on any monitor or in the user's compositor, so it runs under any desktop
            (GNOME, KDE, Hyprland, X11), over SSH and in CI. Preferred when `sway` is installed.
  hyprland  Nested Hyprland on a hidden workspace. Needs a running Hyprland session, nothing extra to install.

Both hand back the same small surface: runtime dir, Wayland socket, run a script, list windows, focus a window.

Lifecycle: opening a desk takes a file lock on its name and starts one keeper process (`engine/keeper.py`) that owns
everything on the desk. Whoever holds the lock owns the desk; when the lock goes, the keeper closes the desk.
"""

from __future__ import annotations

import fcntl
import functools
import json
import os
import re
import secrets
import select
import shlex
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from . import hypr_ipc, keeper
from .config import sanitize_slug

UID = os.getuid()
RT_ROOT = Path(f"/tmp/c{UID}")  # short: a Unix socket path may be 107 bytes at most
STATE = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "agent-desk"
DESKS = STATE / "desks"
SESSION_RT = Path(f"/run/user/{UID}")

# Apps get these variables and nothing else. A list of what to remove would always miss somebody's DATABASE_URL.
_KEEP = re.compile(
    r"^(PATH|LANG|LANGUAGE|LC_\w+|TZ|USER|LOGNAME|SHELL|TERM|COLORTERM|XCURSOR_\w+|XDG_DATA_DIRS|XDG_CONFIG_DIRS|LOCALE_ARCHIVE|NIX_PROFILES|NIX_SSL_CERT_FILE"
    r"|LD_LIBRARY_PATH|GI_TYPELIB_PATH|GDK_PIXBUF_MODULE_FILE|FONTCONFIG_\w+|JAVA_HOME|LIBVA_\w+|VDPAU_DRIVER|GBM_\w+|DRI_PRIME|MESA_\w+|VK_\w+|NVD_BACKEND|__GLX?_\w+|__EGL_\w+|__NV_\w+|WLR_\w+)$"
)


def base_env() -> dict[str, str]:
    """AGENT_DESK_PASS_ENV=http_proxy,FOO lets named extras through."""
    extra = {n.strip() for n in os.environ.get("AGENT_DESK_PASS_ENV", "").split(",")}
    return {k: v for k, v in os.environ.items() if _KEEP.match(k) or k in extra}


def sway_binary() -> str | None:
    p = os.environ.get("AGENT_DESK_SWAY") or shutil.which("sway")
    return p if p and os.access(p, os.X_OK) else None


def available() -> list[str]:
    if not shutil.which("dbus-daemon"):
        return []
    out = []
    if sway_binary():
        out.append("sway")
    if shutil.which("Hyprland") and (SESSION_RT / "hypr").is_dir():
        out.append("hyprland")
    return out


# -- a wall between apps and the user's session ------------------------------------------------------------------------
@functools.cache
def can_wall() -> bool:
    exe = shutil.which("bwrap")
    try:
        return bool(exe) and subprocess.run([exe, "--dev-bind", "/", "/", "--tmpfs", str(SESSION_RT), "true"], capture_output=True, timeout=5).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def wall(rt: Path, display: str = "", hide: tuple[Path, ...] = ()) -> list[str]:
    """
    A command prefix after which the user's session does not exist: its Wayland, X11, D-Bus, compositor, keyring and
    audio sockets, and every other desk, are absent from the app's file system. Files stay visible; this is a wall
    around the desktop, not a jail.
    """
    out = ["bwrap", "--dev-bind", "/", "/"]
    for d in dict.fromkeys((SESSION_RT, Path(os.environ.get("XDG_RUNTIME_DIR") or SESSION_RT), Path("/run/dbus"), RT_ROOT, Path("/tmp/.X11-unix"), *hide)):
        if d.is_dir() and d.resolve() not in (Path("/"), Path("/tmp"), Path.home()):
            out += ["--tmpfs", str(d.resolve())]
    out += ["--bind", str(rt), str(rt)]
    x = Path("/tmp/.X11-unix") / f"X{display.lstrip(':').split('.')[0]}"
    if display and x.exists():
        out += ["--bind", str(x), str(x)]
    return out


# -- names and records -------------------------------------------------------------------------------------------------
def _private_dir(p: Path) -> Path:
    p.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = p.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != UID:
        raise RuntimeError(f"{p} is not a directory owned by you")
    if st.st_mode & 0o077:
        p.chmod(0o700)
    return p


def _read(p: Path) -> dict[str, Any]:
    try:
        d = json.loads(p.read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _is_keeper(meta: dict[str, Any]) -> bool:
    try:
        return str(meta["id"]).encode() in Path(f"/proc/{int(meta['keeper'])}/cmdline").read_bytes().split(b"\0")
    except (OSError, KeyError, ValueError, TypeError):
        return False


def desks() -> list[dict[str, Any]]:
    """Open desks. Only looks: listing must never clean up, stop or change anything."""
    return [m for p in sorted(DESKS.glob("*.json")) if (m := _read(p)) and _is_keeper(m)]


def find_desk(name: str) -> dict[str, Any] | None:
    return next((m for m in desks() if m["name"] == name), None)


def stop(meta: dict[str, Any], wait: float = 6.0) -> bool:
    """Ask exactly this desk's keeper to close it. A later desk with the same name is never touched."""
    try:
        fd = os.pidfd_open(int(meta["keeper"]))
    except (OSError, KeyError):
        return True
    try:
        if not _is_keeper(meta):
            return True
        signal.pidfd_send_signal(fd, signal.SIGTERM)
        return bool(select.select([fd], [], [], wait)[0])
    except OSError:
        return True
    finally:
        os.close(fd)


def reserve(name: str) -> tuple[str, int]:
    """Claim a desk name for as long as the returned file stays open. Two sessions can never share or kill a desk."""
    slug = sanitize_slug(name, "desk")
    _private_dir(DESKS)
    fd = os.open(DESKS / f"{slug}.lock", os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise RuntimeError(f"The desk name '{slug}' is in use by another session. Pick another name.") from None
    return slug, fd


def sweep() -> None:
    """Remove what a killed keeper left. Only desks whose lock is free, so nobody owns them, and only by desk id."""
    for spec_file in RT_ROOT.glob("*/keeper.json"):
        spec = _read(spec_file)
        try:
            fd = os.open(spec["lock"], os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW)
        except (OSError, KeyError, TypeError):
            continue
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if spec.get("rt") != str(spec_file.parent) or _is_keeper(spec | {"keeper": _pid_in(spec_file.parent)}):
                continue
            tag = f"AGENT_DESK_ID={spec['id']}".encode()
            for d in Path("/proc").iterdir():
                try:
                    if d.name.isdigit() and tag in (d / "environ").read_bytes().split(b"\0") and (s := keeper.stat_of(int(d.name))):
                        keeper.send(int(d.name), s[1], signal.SIGKILL)
                except OSError:
                    pass
            meta = Path(spec["meta"])
            if _read(meta).get("id") == spec["id"]:
                meta.unlink(missing_ok=True)
            shutil.rmtree(spec_file.parent, ignore_errors=True)
        except OSError:
            pass
        finally:
            os.close(fd)


def _pid_in(rt: Path) -> int:
    try:
        return int((rt / "keeper.pid").read_text())
    except (OSError, ValueError):
        return 0


# -- screens -----------------------------------------------------------------------------------------------------------
def boot(name: str, *, width: int, height: int) -> "Screen":
    want = os.environ.get("AGENT_DESK_SCREEN", "").strip().lower()
    have = available()
    if want and want not in have:
        raise RuntimeError(f"AGENT_DESK_SCREEN={want} is not available here (available: {', '.join(have) or 'none'})")
    kind = want or (have[0] if have else "")
    if not kind:
        raise RuntimeError("No private screen is available. Install the `sway` package (it runs hidden; your desktop does not change), or run inside Hyprland.")
    sweep()
    slug, lock = reserve(name)
    try:
        return (SwayScreen if kind == "sway" else HyprScreen)(slug, lock, width, height)
    except BaseException:
        os.close(lock)
        raise


class Screen:
    kind = ""
    commands: list[list[str]]

    def __init__(self, name: str, lock: int, width: int, height: int):
        self.name, self._lock, self.width, self.height = name, lock, width, height
        self._proc: subprocess.Popen[bytes] | None = None
        self.meta: dict[str, Any] = {}
        t0 = time.monotonic()
        log = ""
        for attempt in range(2):
            self._prepare()
            env = self._env(attempt)
            if env is None:
                break
            with open(self.rt / "screen.log", "w+") as lf:  # still readable after the keeper has removed the folder
                (self.rt / "keeper.json").write_text(json.dumps({
                    "id": self.id, "rt": str(self.rt), "lock": str(DESKS / f"{name}.lock"), "meta": str(DESKS / f"{name}.json"),
                    "commands": [["dbus-daemon", f"--config-file={self._bus_config()}", "--nofork", "--nopidfile"], self._command()],
                    "env": {**base_env(), "HOME": str(Path.home()), "XDG_RUNTIME_DIR": str(self.rt), "XDG_SESSION_TYPE": "wayland", "DBUS_SESSION_BUS_ADDRESS": self.bus, "AGENT_DESK_ID": self.id, **env},
                }))
                try:
                    self._start([sys.executable, "-I", "-S", keeper.__file__, self.id, str(self.rt / "keeper.json")])
                    if self._wait_up(8.0 if self.kind == "sway" else 12.0):
                        self.meta.update(width=width, height=height, compositor=self.kind, name=name, id=self.id, runtime_dir=str(self.rt), created_at=round(time.time(), 2), boot_s=round(time.monotonic() - t0, 3))
                        self._publish()
                        return
                    self._abort()
                    lf.seek(0)
                    log = lf.read()[-800:]
                except BaseException:
                    self._abort()
                    raise
        raise RuntimeError(f"The private {self.kind} screen did not start.\n{log}")

    def _prepare(self) -> None:
        _private_dir(RT_ROOT)
        self.id = secrets.token_hex(12)
        while True:
            self.rt = RT_ROOT / secrets.token_hex(3)
            try:
                self.rt.mkdir(mode=0o700)  # fails if taken: another desk's folder is never reused or removed
                break
            except FileExistsError:
                pass
        self.bus = f"unix:path={self.rt}/bus.sock"

    def _bus_config(self) -> Path:
        """
        A session bus that can start nothing. The stock one would launch portals, keyrings and file choosers on demand
        with the user's real home folder, so an app on a desk could show the user's files to an agent.
        """
        p = self.rt / "bus.conf"
        p.write_text(
            '<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN" "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">\n'
            f"<busconfig><type>session</type><listen>{self.bus}</listen><auth>EXTERNAL</auth>"
            '<policy context="default"><allow send_destination="*" eavesdrop="true"/><allow eavesdrop="true"/><allow own="*"/></policy></busconfig>\n'
        )
        return p

    def _env(self, attempt: int) -> dict[str, str] | None:
        raise NotImplementedError

    def _command(self) -> list[str]:
        raise NotImplementedError

    def _start(self, cmd: list[str]) -> None:
        self._proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def _up(self) -> bool:
        raise NotImplementedError

    def _wait_up(self, limit: float) -> bool:
        end = time.monotonic() + limit
        seen = False
        while time.monotonic() < end:
            pid = _pid_in(self.rt)
            if pid:
                seen = True
                self.meta = {"id": self.id, "keeper": pid}
                self.wayland = next((p for p in sorted(self.rt.glob("wayland-*")) if p.suffix != ".lock"), None)
                if self.wayland and (self.rt / "bus.sock").exists() and self._up():
                    self.meta["wayland_display"] = self.wayland.name
                    return True
            if (seen and not pid) or (self._proc and self._proc.poll() is not None):
                return False
            time.sleep(0.004)
        return False

    def _abort(self) -> None:
        if self.meta:
            stop(self.meta)
        elif self._proc:
            self._proc.terminate()
        self._reap()
        shutil.rmtree(self.rt, ignore_errors=True)
        self.meta = {}

    def _reap(self) -> None:
        if self._proc:
            try:
                self._proc.wait(6)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait()

    def _publish(self) -> None:
        tmp = DESKS / f"{self.name}.tmp"
        tmp.write_text(json.dumps(self.meta, indent=1))
        tmp.chmod(0o600)
        os.replace(tmp, DESKS / f"{self.name}.json")

    @property
    def wayland_socket(self) -> Path:
        return self.rt / self.meta["wayland_display"]

    @property
    def display(self) -> str:
        try:
            return (self.rt / "display").read_text().strip()
        except OSError:
            return ""

    def app_env(self) -> dict[str, str]:
        env = {"XDG_RUNTIME_DIR": str(self.rt), "WAYLAND_DISPLAY": self.meta["wayland_display"], "DBUS_SESSION_BUS_ADDRESS": self.bus, "XDG_SESSION_TYPE": "wayland", "XDG_CURRENT_DESKTOP": self.kind, "DISPLAY": self.display}
        return {k: v for k, v in env.items() if v}

    def run(self, script: Path) -> None:
        raise NotImplementedError

    def windows(self) -> list[dict[str, Any]]:
        raise NotImplementedError

    def _focus(self, win: str) -> None:
        raise NotImplementedError

    def focus(self, win: str) -> None:
        """Raises unless the window really has the focus: the next step may type."""
        self._focus(win)
        end = time.monotonic() + 1.0
        while time.monotonic() < end:
            if any(c["id"] == win and c["focused"] for c in self.windows()):
                return
            time.sleep(0.01)
        raise RuntimeError("the window did not take the focus")

    def close(self) -> None:
        """Safe to call twice: it can only ever reach the desk it opened."""
        if self._lock < 0:
            return
        stop(self.meta)
        self._reap()
        os.close(self._lock)
        self._lock = -1


class SwayScreen(Screen):
    kind = "sway"

    def _env(self, attempt: int) -> dict[str, str]:
        env = {"WLR_BACKENDS": "headless", "WLR_LIBINPUT_NO_DEVICES": "1", "XDG_CURRENT_DESKTOP": "sway"}
        return env | ({"WLR_RENDERER": "pixman"} if attempt else {})  # second try, no usable GPU: draw on the CPU

    def _command(self) -> list[str]:
        cfg = self.rt / "sway.conf"
        cfg.write_text(
            f"output HEADLESS-1 resolution {self.width}x{self.height} position 0 0\n"
            "output * background #202020 solid_color\n"
            "default_border none\ndefault_floating_border none\nfocus_follows_mouse no\nfocus_on_window_activation focus\n"
            # No dialog may be larger than the screen, or its buttons could never be reached.
            f"floating_maximum_size {self.width} x {self.height}\nxwayland enable\n"
            f"exec printenv DISPLAY > {self.rt}/display\n"
        )
        return [str(sway_binary()), "-c", str(cfg), "--unsupported-gpu"]

    def _up(self) -> bool:
        ipc = next(iter(self.rt.glob("sway-ipc*.sock")), None)
        self._ipc = str(ipc)
        return bool(ipc)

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

    def _command_ok(self, cmd: str) -> None:
        r = self._msg(0, cmd)
        if not (isinstance(r, list) and r and all(x.get("success") for x in r)):
            raise RuntimeError(f"the desk refused: {(r or [{}])[0].get('error') or r}")

    def run(self, script: Path) -> None:
        self._command_ok(f"exec {script}")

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
                out.append({"id": str(n["id"]), "title": n.get("name") or "", "app": n.get("app_id") or (n.get("window_properties") or {}).get("class") or "", "pid": int(n["pid"]), "focused": bool(n.get("focused"))})
        return sorted(out, key=lambda c: int(c["id"]))

    def _focus(self, win: str) -> None:
        self._command_ok(f"[con_id={int(win)}] focus")


class HyprScreen(Screen):
    kind = "hyprland"
    last_error = ""

    def _env(self, attempt: int) -> dict[str, str] | None:
        if attempt:
            return None
        hosts = [SESSION_RT / (os.environ.get("WAYLAND_DISPLAY") or "wayland-1"), *(p for p in sorted(SESSION_RT.glob("wayland-*")) if p.suffix != ".lock")]
        host = next((p for p in hosts if p.exists()), None)
        if not host:
            raise RuntimeError("no Wayland session to nest a private Hyprland screen in; install `sway` instead")
        no = {f"HYPRLAND_{k}": "1" for k in ("NO_SD_VARS", "NO_SD_NOTIFY", "NO_SD_TARGET", "NO_CRASHREPORTER")}
        return {"WAYLAND_DISPLAY": str(host), "XDG_CURRENT_DESKTOP": "Hyprland", **no}

    def _command(self) -> list[str]:
        cfg = self.rt / "hypr.lua"
        cfg.write_text(
            f"""hl.config({{
  general = {{ gaps_in = 0, gaps_out = 0, border_size = 1, layout = "dwindle" }},
  animations = {{ enabled = false }},
  decoration = {{ blur = {{ enabled = false }}, shadow = {{ enabled = false }} }},
  misc = {{ disable_hyprland_logo = true, disable_splash_rendering = true, force_default_wallpaper = 0, enable_anr_dialog = false }},
  cursor = {{ inactive_timeout = 0.25 }},
  ecosystem = {{ no_update_news = true, no_donation_nag = true }},
  xwayland = {{ enabled = true }},
}})
hl.monitor({{ output = "HEADLESS-1", mode = "{self.width}x{self.height}@60", position = "0x0", scale = 1 }})
hl.monitor({{ output = "WAYLAND-1", disabled = true }})
"""
        )
        return ["Hyprland", "--config", str(cfg)]

    def _start(self, cmd: list[str]) -> None:
        # Started by the user's compositor, so that it opens on a hidden workspace without taking the focus.
        host = _host_hyprland()
        hypr_ipc.dispatch(host, f"hl.dsp.exec_cmd({_lua('exec ' + shlex.join(cmd))}, {{ workspace = {_lua(f'name:agent-desk-{self.name} silent')} }})")

    def _up(self) -> bool:
        sock = next((d / ".socket.sock" for d in (self.rt / "hypr").glob("*") if (d / ".socket.sock").exists()), None)
        if not sock:
            return False
        self._ipc = str(sock)
        if not hypr_ipc.wait_ready(self._ipc, 8.0):
            return False
        probe = self.rt / "probe.sh"
        probe.write_text(f"#!/bin/sh\nprintenv DISPLAY > {self.rt}/display.tmp\nmv {self.rt}/display.tmp {self.rt}/display\n")
        probe.chmod(0o700)
        hypr_ipc.dispatch(self._ipc, f"hl.dsp.exec_cmd({_lua('exec ' + str(probe))})")
        end = time.monotonic() + 8.0
        made = False
        while time.monotonic() < end:
            try:
                made = made or hypr_ipc.request(self._ipc, "output create headless HEADLESS-1", timeout=5.0).strip() == "ok"
                if made and (self.rt / "display").exists() and any(m.get("name") == "HEADLESS-1" for m in hypr_ipc.request_json(self._ipc, "monitors")):
                    hypr_ipc.request(self._ipc, "dismissnotify -1", timeout=1.0)
                    return True
            except hypr_ipc.HyprIPCError:
                pass
            time.sleep(0.005)
        return False

    def run(self, script: Path) -> None:
        hypr_ipc.dispatch(self._ipc, f"hl.dsp.exec_cmd({_lua('exec ' + str(script))})")

    def windows(self) -> list[dict[str, Any]]:
        try:
            cs = hypr_ipc.request_json(self._ipc, "clients")
            active = hypr_ipc.request_json(self._ipc, "activewindow").get("address")
        except (hypr_ipc.HyprIPCError, ValueError, AttributeError):
            return []
        for c in cs:
            # A dialog larger than the screen would have its buttons out of reach.
            (x, y), (w, h) = c.get("at") or (0, 0), c.get("size") or (0, 0)
            if c.get("floating") and (x < 0 or y < 0 or x + w > self.width or y + h > self.height):
                nw, nh, win = min(w, self.width), min(h, self.height), _lua("address:" + c["address"])
                for call in ([f"resize({{ x = {nw}, y = {nh}, window = {win} }})"] if (nw, nh) != (w, h) else []) + [f"move({{ x = {(self.width - nw) // 2}, y = {(self.height - nh) // 2}, window = {win} }})"]:
                    try:
                        hypr_ipc.dispatch(self._ipc, f"hl.dsp.window.{call}")
                    except hypr_ipc.HyprIPCError as exc:
                        self.last_error = str(exc)
        return [{"id": c["address"], "title": c.get("title") or "", "app": c.get("class") or "", "pid": int(c.get("pid") or 0), "focused": c["address"] == active} for c in cs if c.get("mapped", True)]

    def _focus(self, win: str) -> None:
        hypr_ipc.dispatch(self._ipc, f"hl.dsp.focus({{ window = {_lua('address:' + win)} }})")


def _host_hyprland() -> str:
    """The user's compositor, also when this process was started without its environment (from a service, over SSH)."""
    try:
        p = hypr_ipc.main_socket_path()
        if os.path.exists(p):
            return p
    except hypr_ipc.HyprIPCError:
        pass
    live = sorted((SESSION_RT / "hypr").glob("*/.socket.sock"), key=lambda s: s.stat().st_mtime, reverse=True)
    for s in live:
        if hypr_ipc.wait_ready(str(s), 0.3):
            return str(s)
    raise RuntimeError("no running Hyprland session was found; install `sway` instead")


def _lua(s: str) -> str:
    if any(ord(c) < 32 for c in s):
        raise ValueError("control characters are not allowed here")
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'
