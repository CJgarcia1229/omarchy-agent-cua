"""
Private screens a desk can live on.

  sway      Fully headless. Nothing appears on any monitor or in the user's compositor, so it runs under any desktop
            (GNOME, KDE, Hyprland, X11), over SSH and in CI. Preferred when `sway` is installed.
  hyprland  Nested Hyprland on a hidden workspace. Needs a running Hyprland session, nothing extra to install.

Both hand back the same small surface: runtime dir, Wayland socket, run a script, list windows, focus a window.

Lifecycle: opening a desk takes a file lock on its name and starts one keeper process (`engine/keeper.py`) that owns
everything on the desk in its own PID namespace. When this process ends, however it ends, the keeper closes the desk.

Two walls, both bubblewrap. The outer one is around the whole desk: its own processes, /tmp and /dev, and none of the
user's session sockets. The inner one is around each app and gives it the real /tmp back, because that is where files
are exchanged, minus the sockets in it.
"""

from __future__ import annotations

import fcntl
import functools
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from . import hypr_ipc, keeper
from .wl import peer_ns
from .config import sanitize_slug
from .poll import ready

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


# -- walls -------------------------------------------------------------------------------------------------------------
X11 = Path("/tmp/.X11-unix")


def _gpu() -> list[str]:
    """Of the user's devices a desk gets only the GPU. No /dev/uinput, which could move the real mouse, no camera."""
    nodes = [d for d in (Path("/dev/dri"), Path("/dev/kfd"), *sorted(Path("/dev").glob("nvidia*"))) if d.exists()]
    return ["--dev", "/dev", *(a for d in nodes for a in ("--dev-bind", str(d), str(d)))]


def _hidden(*more: Path) -> list[str]:
    """The user's session (Wayland, D-Bus, sound, keyring, compositor control) and whatever else is named."""
    dirs = {d.resolve() for d in (SESSION_RT, Path(os.environ.get("XDG_RUNTIME_DIR") or SESSION_RT), Path("/run/dbus"), *more) if d.is_dir()}
    keep = Path.home().resolve()
    big = {d for d in dirs if d in (Path("/"), Path("/tmp"), keep) or d in keep.parents}
    out = [a for d in sorted(dirs - big) for a in ("--tmpfs", str(d))]
    # A session that keeps its sockets in a folder too big to hide, such as /tmp: hide each of them.
    loose = {p for d in big & {Path(os.environ.get("XDG_RUNTIME_DIR") or SESSION_RT).resolve()} for n in ("wayland-*", "bus", "pipewire-*", "hypr", "pulse", "sway-ipc.*") for p in d.glob(n)}
    for v in ("WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS", "PULSE_SERVER", "PIPEWIRE_REMOTE", "SWAYSOCK"):
        loose |= {Path(p) for p in re.findall(r"(?:^|unix:path=|unix:)(/[^,;]+)", os.environ.get(v, ""))}
    for p in sorted({p.resolve() for p in loose if p.exists()}):
        if p not in big and not any(d in p.parents for d in dirs - big):
            out += ["--tmpfs", str(p)] if p.is_dir() else ["--ro-bind", "/dev/null", str(p)]
    return out


def desk_box(rt: Path, host_socket: Path | None = None) -> list[str]:
    """Around the whole desk. A private /tmp keeps its X server from touching the locks of the user's."""
    out = ["--die-with-parent", "--unshare-pid", "--unshare-ipc", "--as-pid-1", "--bind", "/", "/", *_gpu(), "--proc", "/proc", *_hidden()]
    if host_socket:  # nested Hyprland draws into a hidden window of the user's compositor; the app wall covers this again
        out += ["--bind", str(host_socket), str(host_socket)]
    out += ["--perms", "1777", "--tmpfs", "/tmp", "--perms", "1777", "--dir", str(X11), "--bind", str(rt), str(rt), "--bind", "/tmp", str(rt / "host-tmp")]
    # X clients try a machine-wide abstract socket for their display number first. The keeper keeps those of others out of
    # reach, but only on Linux 6.12 or later, so never use a number that the user's X server may have. The desk's X server
    # skips numbers with a lock held by a live process.
    for n in range(10):
        out += ["--ro-bind", str(rt / "taken"), f"/tmp/.X{n}-lock"]
    return out


def app_wall(rt: Path, display: str = "", hide: tuple[Path, ...] = (), cwd: str = "/") -> list[str]:
    """Around one app, inside the desk. Files stay visible: this keeps the desktops apart, it is not a jail."""
    out = ["bwrap", "--bind", "/", "/", *_gpu(), "--bind", str(rt / "host-tmp"), "/tmp", *_hidden(RT_ROOT, *hide)]
    out += ["--bind", str(rt), str(rt), "--tmpfs", str(rt / "host-tmp")]
    if X11.is_dir():
        out += ["--tmpfs", str(X11)]
        if display:
            x = str(X11 / f"X{display.lstrip(':').split('.')[0]}")
            out += ["--bind", x, x]
    return [*out, "--chdir", cwd, "--"]


def seen_inside(p: str | Path, rt: Path) -> str:
    """A path of ours as the desk's own processes see it: they have a private /tmp."""
    p = str(p)
    return f"{rt}/host-tmp{p[4:]}" if p.startswith("/tmp/") and not p.startswith(f"{rt}/") else p


@functools.cache
def wall_error() -> str:
    """Why walls do not work here, or an empty string. Both layers are tried, as they are used."""
    if not shutil.which("bwrap"):
        return "bubblewrap (bwrap) is not installed"
    cmd = ["bwrap", "--unshare-pid", "--bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "bwrap", "--bind", "/", "/", "--dev", "/dev", "--tmpfs", "/tmp", "true"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return str(exc)
    if r.returncode == 0:
        return ""
    hint = ""
    if _sysctl("kernel/apparmor_restrict_unprivileged_userns") == "1":
        hint = " Ubuntu blocks it by default; `sudo sysctl kernel.apparmor_restrict_unprivileged_userns=0` allows it until the next restart."
    elif _sysctl("kernel/unprivileged_userns_clone") == "0":
        hint = " `sudo sysctl kernel.unprivileged_userns_clone=1` allows it until the next restart."
    return f"bubblewrap is not allowed to work here: {r.stderr.strip()[-200:]}.{hint}"


def _sysctl(name: str) -> str:
    try:
        return Path("/proc/sys", name).read_text().strip()
    except OSError:
        return ""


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
        return ready(fd, wait)
    except OSError:
        return True
    finally:
        os.close(fd)


def reserve(name: str, where: Path | None = None) -> tuple[str, int]:
    """Claim a desk name for as long as the returned file stays open. Two sessions can never share or kill a desk."""
    slug = sanitize_slug(name, "desk")
    if where is None:
        _private_dir(DESKS)
    fd = os.open((where or DESKS) / f"{slug}.lock", os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise RuntimeError(f"The desk name '{slug}' is in use by another session. Pick another name.") from None
    _wait_for_last(os.pread(fd, 64, 0))
    return slug, fd


def _wait_for_last(note: bytes) -> None:
    """If a desk's keeper was killed, its processes may need a moment to end. The first one is the last to go."""
    try:
        pid, born = note.split()
        first = os.pidfd_open(int(pid))
    except (ValueError, OSError):
        return
    try:
        if Path(f"/proc/{int(pid)}/stat").read_bytes().rsplit(b")", 1)[1].split()[19] == born:
            ready(first, 5.0)
    except (OSError, IndexError):
        pass
    finally:
        os.close(first)


def _lives(rt: Path) -> bool:
    """Whether any process on this machine is the keeper of the desk in this folder."""
    want = str(rt / "keeper.json").encode()
    for p in os.listdir("/proc"):
        if p.isdigit():
            try:
                if want in Path("/proc", p, "cmdline").read_bytes().split(b"\0"):
                    return True
            except OSError:
                pass
    return False


def _lifeline(rt: Path) -> int:
    """A lock inside the desk's own folder, held by its owner and its keeper for as long as either lives."""
    fd = os.open(rt / "alive.new", os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.rename(rt / "alive.new", rt / "alive")  # so whoever finds it finds it locked
    except BaseException:
        os.close(fd)
        raise
    return fd


def sweep() -> None:
    """
    Remove folders whose keeper was killed. Their processes are gone already: the kernel ended them with it.
    All sessions of this user share the place where the folders are, but each may keep its records elsewhere
    (XDG_STATE_HOME). So nothing counts here but the folder's own lock, and that no process works for it.
    """
    _private_dir(RT_ROOT)
    for rt in RT_ROOT.iterdir():
        if not re.fullmatch(r"[0-9a-f]{6}", rt.name) or rt.is_symlink():
            continue  # not ours
        fd = -1
        try:
            try:
                fd = os.open(rt / "alive", os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except FileNotFoundError:
                if time.time() - rt.stat().st_mtime < 600:
                    continue  # just being made
            if _lives(rt):
                continue
            _strike(_read(rt / "keeper.json"))
            shutil.rmtree(rt, ignore_errors=True)
        except OSError:
            continue  # somebody holds the lock: it lives
        finally:
            if fd >= 0:
                os.close(fd)


def _strike(spec: dict[str, Any]) -> None:
    """Take a dead desk off the list, unless its name has gone to another one."""
    meta = Path(str(spec.get("meta") or "/nowhere/x.json"))
    if _read(meta).get("id") != spec.get("id") or not spec.get("id"):
        return
    try:
        _, fd = reserve(meta.stem, meta.parent)
    except (OSError, RuntimeError):
        return
    try:
        if _read(meta).get("id") == spec["id"]:
            meta.unlink(missing_ok=True)
    finally:
        os.close(fd)


# -- screens -----------------------------------------------------------------------------------------------------------
def boot(name: str, *, width: int, height: int) -> "Screen":
    want = os.environ.get("AGENT_DESK_SCREEN", "").strip().lower()
    have = available()
    if want and want not in have:
        raise RuntimeError(f"AGENT_DESK_SCREEN={want} is not available here (available: {', '.join(have) or 'none'})")
    kind = want or (have[0] if have else "")
    if not kind:
        raise RuntimeError("No private screen is available. Install the `sway` package (it runs hidden; your desktop does not change), or run inside Hyprland.")
    if not shutil.which("bwrap"):
        raise RuntimeError(f"{wall_error()}. It keeps apps on a desk away from your own session, so desks do not open without it.")
    sweep()
    slug, lock = reserve(name)
    try:
        return (SwayScreen if kind == "sway" else HyprScreen)(slug, lock, width, height)
    except BaseException as exc:
        os.close(lock)
        if isinstance(exc, RuntimeError) and wall_error():
            raise RuntimeError(wall_error()) from exc
        raise


class Screen:
    kind = ""
    _seen: list[dict[str, Any]] = []  # the last answer of `windows`

    def __init__(self, name: str, lock: int, width: int, height: int):
        self.name, self._lock, self.width, self.height = name, lock, width, height
        self.meta: dict[str, Any] = {}
        t0 = time.monotonic()
        log = ""
        for soft in self._tries():
            self._allocate()
            try:
                up, log = self._boot(soft)
                if up:
                    self.meta.update(width=width, height=height, compositor=self.kind, name=name, id=self.id, runtime_dir=str(self.rt), created_at=round(time.time(), 2), boot_s=round(time.monotonic() - t0, 3))
                    self._publish()
                    return
            except BaseException:
                self._down()
                raise
            self._down()
        raise RuntimeError(f"The private {self.kind} screen did not start.\n{log}")

    def _allocate(self) -> None:
        _private_dir(RT_ROOT)
        self.id = secrets.token_hex(12)
        self._proc: subprocess.Popen[bytes] | None = None
        self._line: socket.socket | None = None  # to the keeper; when it closes, so does the desk
        self._alive = -1
        while True:
            self.rt = RT_ROOT / secrets.token_hex(3)
            try:
                self.rt.mkdir(mode=0o700)  # fails if taken: another desk's folder is never reused or removed
                break
            except FileExistsError:
                pass
        try:
            self._alive = _lifeline(self.rt)
        except BaseException:
            shutil.rmtree(self.rt, ignore_errors=True)
            raise
        self.bus = f"unix:path={self.rt}/bus.sock"

    def _boot(self, soft: bool) -> tuple[bool, str]:
        (self.rt / "host-tmp").mkdir(mode=0o700)
        (self.rt / "taken").write_text("         1\n")
        code = self.rt / "keeper.py"
        code.write_bytes(Path(keeper.__file__).read_bytes())
        spec = self.rt / "keeper.json"
        env, host_socket = self._env(soft)
        inner_env = {**base_env(), "HOME": str(Path.home()), "XDG_RUNTIME_DIR": str(self.rt), "XDG_SESSION_TYPE": "wayland", "DBUS_SESSION_BUS_ADDRESS": self.bus, "AGENT_DESK_ID": self.id, **env}
        with open(self.rt / "screen.log", "w+") as lf, socket.socket(socket.AF_UNIX) as srv:
            srv.bind(str(self.rt / "owner.sock"))
            srv.listen(1)
            spec.write_text(json.dumps({
                "id": self.id, "name": self.name, "rt": str(self.rt), "meta": str(DESKS / f"{self.name}.json"), "env": inner_env,
                "box": desk_box(self.rt, host_socket), "inside": [seen_inside(sys.executable, self.rt), "-I", "-S", str(code), self.id, str(spec), "inside"],
                "commands": [["dbus-daemon", f"--config-file={self._bus_config()}", "--nofork", "--nopidfile"], self._command()],
            }))
            self._start([sys.executable, "-I", "-S", str(code), self.id, str(spec)])
            up = self._greet(srv) and self._wait_up(8.0 if self.kind == "sway" else 12.0)
            lf.seek(0)
            return up, "" if up else lf.read()[-800:]

    def _greet(self, srv: socket.socket) -> bool:
        """The keeper calls back, gets the name's lock and says which PID namespace is the desk's."""
        srv.settimeout(8)
        try:
            line, _ = srv.accept()
            pid, uid, _ = struct.unpack("3i", line.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if uid != UID or not _is_keeper({"id": self.id, "keeper": pid}):
                line.close()
                return False
            self._line = line
            line.settimeout(8)
            socket.send_fds(line, [b"lock"], [self._lock, self._alive])
            said = json.loads(line.makefile().readline() or "{}")
        except (OSError, ValueError):
            return False
        if "ns" not in said:
            return False
        self.meta = {"id": self.id, "keeper": pid, "ns": int(said["ns"])}
        return True

    def _wait_up(self, limit: float) -> bool:
        end = time.monotonic() + limit
        while time.monotonic() < end:
            sock = next((p for p in sorted(self.rt.glob("wayland-*")) if p.suffix != ".lock"), None)
            if sock and (self.rt / "bus.sock").exists() and self._up():
                self.meta["wayland_display"] = sock.name
                try:
                    self.meta["walled"] = (self.rt / "walled").read_text() == "yes"
                except OSError:
                    self.meta["walled"] = False
                return True
            if self._line is None or ready(self._line, 0.004):
                return False  # the keeper gave up
        return False

    def _down(self) -> None:
        """
        Close the desk and wait until it is gone. The keeper removes the folder. Only if it never got that far, or was
        killed, is it done here, and only while the folder still carries this desk's id.
        """
        if self._line:
            try:
                self._line.settimeout(8)
                self._line.sendall(b"stop")
                while self._line.recv(64):
                    pass
            except OSError:
                pass
            self._line.close()
            self._line = None
        if self._proc:
            try:
                self._proc.wait(2)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait()
        if (not (self.rt / "keeper.json").exists() and self._proc is None) or _read(self.rt / "keeper.json").get("id") == self.id:
            shutil.rmtree(self.rt, ignore_errors=True)
        if self._alive >= 0:
            os.close(self._alive)
            self._alive = -1
        self.meta = {}

    def _tries(self) -> tuple[bool, ...]:
        return (False,)

    def _env(self, soft: bool) -> tuple[dict[str, str], Path | None]:
        """What the compositor needs on top of the basics, and the host socket it draws into, if any."""
        raise NotImplementedError

    def _command(self) -> list[str]:
        raise NotImplementedError

    def _start(self, cmd: list[str]) -> None:
        self._proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def _up(self) -> bool:
        raise NotImplementedError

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

    def _publish(self) -> None:
        tmp = DESKS / f"{self.name}.tmp"
        try:
            tmp.write_text(json.dumps(self.meta, indent=1))
            tmp.chmod(0o600)
            os.replace(tmp, DESKS / f"{self.name}.json")
        finally:
            tmp.unlink(missing_ok=True)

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

    def host_pids(self, wanted: set[int]) -> dict[int, int]:
        """{pid as the desk knows it: pid as we know it}. The desk counts its processes from 1."""
        known = {k: v for k, v in getattr(self, "_pids", {}).items() if peer_ns(v) == self.meta["ns"]}
        if not wanted <= set(known):
            known = {}
            for d in os.listdir("/proc"):
                if d.isdigit() and peer_ns(int(d)) == self.meta["ns"]:
                    try:
                        m = re.search(r"^NSpid:\t(\d+)\t(\d+)", Path("/proc", d, "status").read_text(), re.M)
                    except OSError:
                        continue
                    if m:
                        known[int(m[2])] = int(m[1])
        self._pids = known
        return {k: known[k] for k in wanted if k in known}

    def everyone(self) -> list[int]:
        """All processes on this desk, as numbered outside of it."""
        return [int(d) for d in os.listdir("/proc") if d.isdigit() and peer_ns(int(d)) == self.meta["ns"]]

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
        self._down()
        os.close(self._lock)
        self._lock = -1


class SwayScreen(Screen):
    kind = "sway"

    def __init__(self, *a: Any):
        self._phone: socket.socket | None = None  # one connection for all questions
        self._talk_lock = threading.Lock()
        super().__init__(*a)

    def _tries(self) -> tuple[bool, ...]:
        return (False, True)

    def _env(self, soft: bool) -> tuple[dict[str, str], Path | None]:
        env = {"WLR_BACKENDS": "headless", "WLR_LIBINPUT_NO_DEVICES": "1", "XDG_CURRENT_DESKTOP": "sway"}
        return env | ({"WLR_RENDERER": "pixman"} if soft else {}), None  # second try, no usable GPU: draw on the CPU

    def _command(self) -> list[str]:
        cfg = self.rt / "sway.conf"
        cfg.write_text(
            # Nobody watches this screen, so its rate only decides how soon a change can be seen.
            f"output HEADLESS-1 mode --custom {self.width}x{self.height}@240Hz\noutput HEADLESS-1 position 0 0\n"
            "output * background #202020 solid_color\n"
            "default_border none\ndefault_floating_border none\nfocus_follows_mouse no\nfocus_on_window_activation focus\n"
            # No dialog may be larger than the screen, or its buttons could never be reached.
            f"floating_maximum_size {self.width} x {self.height}\nxwayland enable\n"
            f"exec (printenv DISPLAY || true) > {self.rt}/display.tmp && mv {self.rt}/display.tmp {self.rt}/display\n"
        )
        return [seen_inside(sway_binary() or "sway", self.rt), "-c", str(cfg), "--unsupported-gpu"]

    def _up(self) -> bool:
        ipc = next(iter(self.rt.glob("sway-ipc*.sock")), None)
        self._ipc = str(ipc)
        self._hang_up()
        return bool(ipc) and (self.rt / "display").exists()  # an app started before that would find no X server

    def _msg(self, kind: int, body: str = "") -> Any:
        with self._talk_lock:
            for again in (kind != 0, False):  # a question may be asked twice, a command not
                try:
                    return self._talk(kind, body)
                except (OSError, ValueError):
                    self._hang_up()
                    if not again:
                        raise

    def _hang_up(self) -> None:
        s, self._phone = self._phone, None
        if s:
            s.close()

    def _talk(self, kind: int, body: str) -> Any:
        if self._phone is None:
            s = self._phone = socket.socket(socket.AF_UNIX)
            s.settimeout(3)
            s.connect(self._ipc)
            hypr_ipc.check_peer(s, self.meta["ns"])
        s, b = self._phone, body.encode()
        s.sendall(b"i3-ipc" + struct.pack("<II", len(b), kind) + b)
        buf = b""
        while len(buf) < 14 or len(buf) < 14 + struct.unpack_from("<I", buf, 6)[0]:
            chunk = s.recv(262144)
            if not chunk:
                raise OSError("sway closed the connection")
            buf += chunk
        return json.loads(buf[14:])

    def close(self) -> None:
        with self._talk_lock:
            self._hang_up()
        super().close()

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
            return list(self._seen)  # not being able to ask does not mean that they are gone
        out, todo = [], [tree]
        while todo:
            n = todo.pop()
            todo += n.get("nodes", []) + n.get("floating_nodes", [])
            if n.get("pid"):
                out.append({"id": str(n["id"]), "title": n.get("name") or "", "app": n.get("app_id") or (n.get("window_properties") or {}).get("class") or "", "pid": int(n["pid"]), "focused": bool(n.get("focused")), "rect": [int((n.get("rect") or {}).get(k, 0)) for k in ("x", "y", "width", "height")]})
        self._seen = sorted(out, key=lambda c: int(c["id"]))
        return list(self._seen)

    def _focus(self, win: str) -> None:
        self._command_ok(f"[con_id={int(win)}] focus")


class HyprScreen(Screen):
    kind = "hyprland"
    last_error = ""

    def _env(self, soft: bool) -> tuple[dict[str, str], Path | None]:
        hosts = [SESSION_RT / (os.environ.get("WAYLAND_DISPLAY") or "wayland-1"), *(p for p in sorted(SESSION_RT.glob("wayland-*")) if p.suffix != ".lock")]
        host = next((p for p in hosts if p.is_socket()), None)
        if not host:
            raise RuntimeError("no Wayland session to nest a private Hyprland screen in; install `sway` instead")
        no = {f"HYPRLAND_{k}": "1" for k in ("NO_SD_VARS", "NO_SD_NOTIFY", "NO_SD_TARGET", "NO_CRASHREPORTER")}
        return {"WAYLAND_DISPLAY": str(host), "XDG_CURRENT_DESKTOP": "Hyprland", **no}, host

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

    def _ask(self, how: Any, what: str, **k: Any) -> Any:
        return how(self._ipc, what, ns=self.meta["ns"], **k)

    def _up(self) -> bool:
        sock = next((d / ".socket.sock" for d in (self.rt / "hypr").glob("*") if (d / ".socket.sock").exists()), None)
        if not sock:
            return False
        self._ipc = str(sock)
        if not hypr_ipc.wait_ready(self._ipc, 8.0, ns=self.meta["ns"]):
            return False
        probe = self.rt / "probe.sh"
        probe.write_text(f"#!/bin/sh\nprintenv DISPLAY > {self.rt}/display.tmp\nmv {self.rt}/display.tmp {self.rt}/display\n")
        probe.chmod(0o700)
        self._ask(hypr_ipc.dispatch, f"hl.dsp.exec_cmd({_lua('exec ' + str(probe))})")
        end = time.monotonic() + 8.0
        made = False
        while time.monotonic() < end:
            try:
                made = made or self._ask(hypr_ipc.request, "output create headless HEADLESS-1", timeout=5.0).strip() == "ok"
                if made and (self.rt / "display").exists() and any(m.get("name") == "HEADLESS-1" for m in self._ask(hypr_ipc.request_json, "monitors")):
                    self._ask(hypr_ipc.request, "dismissnotify -1", timeout=1.0)
                    return True
            except hypr_ipc.HyprIPCError:
                pass
            time.sleep(0.005)
        return False

    def run(self, script: Path) -> None:
        self._ask(hypr_ipc.dispatch, f"hl.dsp.exec_cmd({_lua('exec ' + str(script))})")

    def windows(self) -> list[dict[str, Any]]:
        try:
            cs = self._ask(hypr_ipc.request_json, "clients")
            active = self._ask(hypr_ipc.request_json, "activewindow").get("address")
        except (hypr_ipc.HyprIPCError, ValueError, AttributeError):
            return list(self._seen)
        for c in cs:
            # A dialog larger than the screen would have its buttons out of reach.
            (x, y), (w, h) = c.get("at") or (0, 0), c.get("size") or (0, 0)
            if c.get("floating") and (x < 0 or y < 0 or x + w > self.width or y + h > self.height):
                nw, nh, win = min(w, self.width), min(h, self.height), _lua("address:" + c["address"])
                for call in ([f"resize({{ x = {nw}, y = {nh}, window = {win} }})"] if (nw, nh) != (w, h) else []) + [f"move({{ x = {(self.width - nw) // 2}, y = {(self.height - nh) // 2}, window = {win} }})"]:
                    try:
                        self._ask(hypr_ipc.dispatch, f"hl.dsp.window.{call}")
                    except hypr_ipc.HyprIPCError as exc:
                        self.last_error = str(exc)
        self._seen = [{"id": c["address"], "title": c.get("title") or "", "app": c.get("class") or "", "pid": int(c.get("pid") or 0), "focused": c["address"] == active, "rect": [int(v) for v in (*(c.get("at") or (0, 0)), *(c.get("size") or (0, 0)))]} for c in cs if c.get("mapped", True)]
        return list(self._seen)

    def _focus(self, win: str) -> None:
        self._ask(hypr_ipc.dispatch, f"hl.dsp.focus({{ window = {_lua('address:' + win)} }})")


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
