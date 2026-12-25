"""
A desk: one private screen an agent can use like a person would, with nothing shared with the user's desktop.

The caller (Claude, Codex, any model) is the brain. This module is only eyes and hands, built around one idea: a model
round trip costs seconds and an input event costs milliseconds, so do many steps per call and never sleep blindly.

  - `do(steps)` runs a batch. After each step it watches the screen until it stops changing.
  - A step may target visible text that is not on screen yet ("Export..." in a menu the previous step opens). It is
    looked up live and waited for, so a whole menu > dialog > save flow fits in one call.
  - The first step that cannot be done stops the batch and says why. Nothing is guessed.
"""

from __future__ import annotations

import contextlib
import io
import json
import math
import os
import re
import shlex
import shutil
import signal
import sqlite3
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from . import facts, routes, screens, sight
from .config import sanitize_slug
from .poll import ready
from .pulse import Pulse
from .wl import BTN, MODS, Frame, WaylandDesk, WaylandError, parse_key

_WEB = re.compile(r"firefox|librewolf|waterfox|\bzen\b|zen-browser|floorp|palemoon|seamonkey|icecat|tor-?browser|epiphany|falkon|konqueror|qutebrowser|midori|nyxt|\bsurf\b|luakit|dillo|netsurf|opera|ladybird|thorium|helium", re.I)
_BROWSER = re.compile(r"(chrom(e|ium)|brave|vivaldi|msedge|microsoft-edge)", re.I)
# Where browsers keep their profile. Opening the real one would hand the page to the browser on the user's screen.
_PROFILES = (".config/google-chrome", ".config/google-chrome-beta", ".config/chromium", ".config/BraveSoftware", ".config/vivaldi", ".config/microsoft-edge", ".config/opera", ".mozilla", ".config/mozilla", ".zen", ".librewolf")
MAX_WAIT = 300.0
AIM = 2.0  # seconds a replay waits for the window that had the keyboard last time
_STAYS = {"Up", "Down", "Left", "Right", "Tab", "BackSpace", "Prior", "Next", "Page_Up", "Page_Down", "Home", "End"}  # keys that open and close no window
NEAR = 250  # pixels: how far from `near` a label may be
# Compiled shaders and font indexes: no user data, and rebuilding them made Blender show an empty window for ten seconds
# on every start. Linked into each clean home; everything else in it is thrown away.
_WARM = ("nvidia", "mesa_shader_cache", "fontconfig", "blender/vk-spirv-cache", "blender/vk-pipeline-cache", "blender/gl-shader-cache")
VERBS = ("click", "type", "key", "copy", "scroll", "drag", "move", "wait", "wait_gone", "wait_file", "focus", "snap", "repeat")
_COMMON = {"timeout", "optional"}
MAX_SNAPS = 8
MAX_STEPS = routes.MAX_STEPS
_ARGS = {
    "click": {"button", "count", "mods", "near", "nth"},
    "type": {"at", "clear", "enter", "near", "nth"},
    "key": {"times"},
    "copy": {"keys"},
    "scroll": {"dy", "dx"},
    "drag": {"button", "mods"},
    "move": {"near", "nth"},
    "wait": set(), "wait_gone": set(), "wait_file": set(), "focus": set(), "snap": set(),
    "repeat": {"times", "until"},
}


class StepError(RuntimeError):
    pass


class NotThere(StepError):
    """What a step was meant for is not on the screen."""


class Cancelled(StepError):
    pass


class _Died(RuntimeError):
    pass


def check_steps(steps: Any, *, inside: bool = False) -> list[dict[str, Any]]:
    """Validate the whole batch before anything runs, so a typo in step 5 cannot leave steps 1-4 half done."""
    if not isinstance(steps, list) or not steps:
        raise ValueError("`steps` must be a non-empty list")
    if len(steps) > MAX_STEPS:
        raise ValueError(f"at most {MAX_STEPS} steps per call")
    for i, st in enumerate(steps, 1):
        if not isinstance(st, dict):
            raise ValueError(f"step {i} must be an object such as {{\"click\": \"File\"}}")
        verbs = [v for v in VERBS if v in st]
        if len(verbs) != 1:
            raise ValueError(f"step {i} needs exactly one of: {', '.join(VERBS)}")
        v = verbs[0]
        extra = set(st) - {v} - _ARGS[v] - _COMMON
        if extra:
            raise ValueError(f"step {i} ({v}): unknown option {', '.join(sorted(extra))}. Allowed: {', '.join(sorted(_ARGS[v] | _COMMON))}")
        val = st[v]
        if v in ("click", "move"):
            _target_ok(i, val)
        elif v == "scroll":
            _target_ok(i, val, text=False)
            for k in ("dx", "dy"):
                _number(i, k, st.get(k, 0), -200, 200)
            if not (st.get("dy") or st.get("dx")):
                raise ValueError(f"step {i} (scroll) needs dy or dx in wheel notches")
        elif v == "drag":
            if not isinstance(val, list) or not 2 <= len(val) <= 200:
                raise ValueError(f"step {i} (drag) needs a list of 2 to 200 [x, y] points")
            for p in val:
                _target_ok(i, p, text=False)
        elif v == "wait":
            if isinstance(val, str):
                _target_ok(i, val)
            else:
                _number(i, "wait (milliseconds, or the text to wait for)", val, 0, 120_000)
        elif v == "snap":
            if val is not True and not (isinstance(val, list) and len(val) == 4 and all(isinstance(n, (int, float)) and not isinstance(n, bool) and math.isfinite(n) and n >= 0 for n in val)):
                raise ValueError(f"step {i} (snap) takes true for the whole screen, or [x, y, w, h]")
        elif v == "repeat":
            if inside:
                raise ValueError(f"step {i}: a repeat cannot hold another repeat")
            try:
                check_steps(val, inside=True)
            except ValueError as exc:
                raise ValueError(f"step {i} (repeat): {exc}") from None
            if any("snap" in q for q in val):
                raise ValueError(f"step {i} (repeat): no snap inside a repeat")
            if "until" in st and not (isinstance(st["until"], str) and st["until"].strip()):
                raise ValueError(f"step {i} (repeat): until is a text to stop at")
        elif not isinstance(val, str) or (not val.strip() and v != "type"):
            raise ValueError(f"step {i} ({v}) takes a string")
        if v == "copy" and val not in ("selection", "all"):
            raise ValueError(f"step {i} (copy) takes \"selection\" or \"all\"")
        if v == "type" and len(val) > 20_000:
            raise ValueError(f"step {i} (type): at most 20000 characters per step")
        if v == "key" or "keys" in st:
            try:
                parse_key(str(val if v == "key" else st["keys"]))
            except ValueError as exc:
                raise ValueError(f"step {i}: {exc}") from None
        if "at" in st:
            _target_ok(i, st["at"])
        if "near" in st:
            _target_ok(i, st["near"], text=False)
        if not isinstance(st.get("optional", False), bool):
            raise ValueError(f"step {i}: optional is true or false")
        for k, lo, hi in (("timeout", 0, MAX_WAIT), ("count", 1, 3), ("times", 1, 500 if v == "repeat" else 100), ("nth", 1, 999)):
            if k in st:
                _number(i, k, st[k], lo, hi)
        if st.get("button", "left") not in BTN:
            raise ValueError(f"step {i}: button must be left, right or middle")
        mods = st.get("mods") or []
        if not isinstance(mods, list) or any(m not in MODS for m in mods):
            raise ValueError(f"step {i}: mods is a list of {', '.join(MODS)}")
    return steps


def _number(i: int, what: str, v: Any, lo: float, hi: float) -> None:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= hi:  # also refuses NaN
        raise ValueError(f"step {i}: {what} must be a number from {lo:g} to {hi:g}")


def _target_ok(i: int, t: Any, text: bool = True) -> None:
    if isinstance(t, str) and text and t.strip():
        return
    if isinstance(t, (list, tuple)) and len(t) == 2 and all(isinstance(n, (int, float)) and not isinstance(n, bool) and math.isfinite(n) for n in t):
        return
    if text and isinstance(t, dict) and set(t) == {"like"}:
        r = t["like"]
        if isinstance(r, list) and len(r) == 4 and all(isinstance(n, (int, float)) and not isinstance(n, bool) and math.isfinite(n) and n >= 0 for n in r) and 6 <= r[2] <= 400 and 6 <= r[3] <= 400:
            return
        raise ValueError(f"step {i}: like takes [x, y, w, h] in your last screenshot, 6 to 400 pixels a side")
    raise ValueError(f"step {i}: target must be [x, y]" + (", the visible text, or {\"like\": [x, y, w, h]}" if text else ""))


class Desk:
    restless = False  # something small, such as a spinner, was still moving when the last step settled
    _hums = False  # an app here never goes to sleep (a game, a video), so its sleep says nothing
    _ref: Frame | None = None  # the screen just before the last input went in
    _at: tuple[int, int] | None = None  # where the last click went
    _due: float | None = None  # when a `repeat` has to be over
    _then: dict[str, Any] | None = None  # for a replay: all that is known about the current step
    _in: Any = None  # the window that had the keyboard when that was last asked
    _gap = False  # something optional stayed away on a replay, and nothing has been compared with the screen since
    _lost = False  # too much was done here to keep it
    _were: set[tuple[str, str]] = set()  # the windows and their titles before this batch's previous step
    _mark: dict[str, Any] = {}  # what is noted about the current step
    _window = ""  # the first window of the first app
    _tabs: frozenset[str] = frozenset()  # windows of a browser that were open here at any time
    _field: tuple[float, float, Any] | None = None  # the same, and what was there before
    _spot: dict[str, Any] | None = None  # for a replay: what the place of the current step looked like last time
    _paused: Frame | None = None  # the screen before a wait that was just a number of milliseconds
    shown: Frame | None = None  # what the model saw last: `like` points into it
    _known: "_Known | None" = None  # what earlier starts of the app taught
    _first: tuple[str, str] | None = None  # its first window: (id, title), until it is clear what that was
    _input_at = 0.0  # when the last input went in
    _touched = False  # whether it has had any input yet
    app, opened, browser = "", 0, False  # the first thing opened here, how many there were, whether it was a browser

    def __init__(self, name: str, *, width: int = 1280, height: int = 800, profile: str = "clean"):
        if profile not in ("clean", "saved", "mine"):
            raise ValueError("profile must be clean, saved or mine")
        self.name = sanitize_slug(name, "desk")
        self.lock = threading.RLock()
        self._stop = threading.Event()
        self.screen = screens.boot(self.name, width=max(640, min(2560, int(width))), height=max(480, min(1600, int(height))))
        self.rt = self.screen.rt
        try:
            self.wl = self._connect()
            self.profile = profile
            if profile == "mine":
                self.home = Path.home()
            elif profile == "saved":
                self.home = screens.STATE / "homes" / self.name
            else:
                self.home = self.rt / "home"
            self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
            if profile != "mine":
                (self.home / "tmp").mkdir(mode=0o700, exist_ok=True)
                for c in _WARM:
                    link, real = self.home / ".cache" / c, screens.STATE / "cache" / c
                    for p in (link.parent, real):
                        p.mkdir(mode=0o700, parents=True, exist_ok=True)
                    if not link.is_symlink() and not link.exists():
                        link.symlink_to(real)
        except BaseException:
            self.screen.close()
            raise
        self.reader = sight.Reader()
        self.glance = sight.Reader()  # for small pieces, as the first one remembers the last whole screen
        self.pulse = Pulse(lambda: self.screen.host_pids({c["pid"] for c in self.screen.windows()}).values())
        self.last: Frame | None = None
        self._prev: Frame | None = None  # the screen before this batch's previous step: tells a new label from an old one
        self._n = 0
        self._bg: Any = None
        self.snaps: list[tuple[int, Any]] = []
        self.trail: list[dict[str, Any]] = []  # what was done here, for `remember`
        self._used: dict[tuple[int, ...], Any] = {}  # what `like` pointed at in the current step
        self._pics: dict[tuple[int, ...], Any] = {}  # for a replay: what it pointed at then

    def _connect(self) -> WaylandDesk:
        wl = WaylandDesk(self.screen.wayland_socket, allowed_root=self.rt, ns=self.screen.meta["ns"])
        wl.pointer_file = self.rt / "pointer"
        return wl

    def _online(self) -> None:
        """
        Call again after a broken connection, and let go of what it was holding (tests/desk_safety.py, stalled).
        """
        if self.wl.broken:
            old, self.wl = self.wl, self._connect()
            self.wl.take_over(old)

    def cancel(self) -> None:
        """Make whatever is running give up at its next wait. Safe from any thread."""
        self._stop.set()

    def _sleep(self, sec: float) -> None:
        if self._stop.wait(sec):
            raise Cancelled("the desk is closing")

    # -- apps ---------------------------------------------------------------------------------------------------
    def _env(self) -> dict[str, str]:
        env = self.screen.app_env()
        # No system bus: an app on a desk must not reach login, network or Bluetooth services of the real machine, and
        # browsers abort when that bus drops them for having too many clients.
        env["DBUS_SYSTEM_BUS_ADDRESS"] = env.get("DBUS_SESSION_BUS_ADDRESS", "unix:path=/nonexistent")
        env.update(NO_AT_BRIDGE="1", GTK_USE_PORTAL="0", GIO_USE_VFS="local", GSETTINGS_BACKEND="keyfile", GTK_A11Y="none", QT_ACCESSIBILITY="0", QT_QPA_PLATFORM="wayland;xcb")
        if self.profile != "mine":
            h = self.home
            env.update(HOME=str(h), XDG_CONFIG_HOME=str(h / ".config"), XDG_DATA_HOME=str(h / ".local/share"), XDG_CACHE_HOME=str(h / ".cache"), XDG_STATE_HOME=str(h / ".local/state"), TMPDIR=str(h / "tmp"))
        else:
            env.update({"HOME": str(self.home)}, **{k: os.environ[k] for k in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME") if k in os.environ})
        env["APPIMAGE_EXTRACT_AND_RUN"] = "1"  # mounting an AppImage needs a setuid helper, which the wall rules out
        return env

    def _wall(self, cwd: str) -> list[str]:
        hide = browser_profiles_in_use()
        if self.profile == "mine":
            conf = Path(os.environ.get("XDG_CONFIG_HOME") or self.home / ".config")
            hide += [self.home / p for p in _PROFILES] + [conf / Path(p).name for p in _PROFILES if p.startswith(".config/")]
        return screens.app_wall(self.rt, self.screen.display, tuple(hide), cwd)

    def _browser_cmd(self, argv: list[str]) -> list[str]:
        """
        Always a private browser profile. Wrappers this cannot see through are covered too: they find the private home
        folder, or with profile "mine" an empty folder where the user's browser profile would be.
        """
        prof = (self.home if self.profile != "mine" else self.rt / "home") / "browser"
        prefs = prof / "Default" / "Preferences"
        if not prefs.exists():
            prefs.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            # No private windows, guests or second users: `_only_local` counts on one history that tells everything.
            (prof / "Local State").write_text(json.dumps({"profile": {"browser_guest_enabled": False, "add_person_enabled": False}}))
            prefs.write_text(json.dumps({"credentials_enable_service": False, "profile": {"password_manager_enabled": False}, "incognito": {"mode_availability": 1}, "browser": {"has_seen_welcome_page": True}}))
        rest = [a for a in argv[1:] if not a.startswith("--user-data-dir")]
        if self.profile == "clean":
            rest.insert(0, "--disable-extensions")  # system-wide ones would open their own tabs
        return [argv[0], f"--user-data-dir={prof}", "--no-first-run", "--no-default-browser-check", "--password-store=basic", "--ozone-platform=wayland", "--disable-features=Translate", *rest]

    def launch(self, app: str, *, env: dict[str, str] | None = None, cwd: str | None = None, timeout: float = 20.0) -> dict[str, Any]:
        with self.lock:
            app, timeout = app.strip(), timeout * self._slack()
            if re.match(r"^(https?|file)://", app) or app.startswith("about:"):
                exe = next((b for b in ("google-chrome-stable", "chromium", "brave", "google-chrome") if shutil.which(b)), None)
                if not exe:
                    raise RuntimeError("no Chromium-family browser is installed")
                argv = [exe, app]
            else:
                argv = shlex.split(resolve_command(app))
            pre: list[str] = []
            while argv and (Path(argv[0]).name == "env" or re.match(r"^[A-Za-z_]\w*=", argv[0])):  # "env FOO=1 google-chrome"
                pre.append(argv.pop(0))
            if pre and pre[0].partition("=")[1]:
                pre.insert(0, "env")
            if not argv:
                raise ValueError("`app` is empty")
            if not (shutil.which(argv[0]) or Path(argv[0]).exists()):
                raise RuntimeError(f"{argv[0]!r} is not installed")
            browser = bool(_BROWSER.search(Path(argv[0]).name))
            self.opened += 1
            self._touched = False
            if self.opened == 1:
                self.app, self.browser = app, browser
            if browser:
                argv = self._browser_cmd(argv)
            for k in env or {}:
                if not re.match(r"^[A-Za-z_]\w{0,63}$", k):
                    raise ValueError(f"invalid environment variable name {k!r}")
            known = _Known(Path(shutil.which(argv[0]) or argv[0]).name if self.profile != "mine" else "")
            try:
                return self._start([*pre, *argv], env, cwd, timeout, known)
            except _Died as exc:
                # Something else on this machine may have taken all video memory. Then draw on the CPU.
                if browser:  # one that dies at startup has almost always lost the GPU
                    return self._start([*pre, argv[0], "--disable-gpu", *argv[1:]], env, cwd, timeout, known)
                if not re.search(r"gpu|vulkan|\begl\b|\bglx?\b|opengl|video memory|nvidia", str(exc), re.I) or "LIBGL_ALWAYS_SOFTWARE" in (env or {}):
                    raise
                return self._start([*pre, *argv], {**(env or {}), "LIBGL_ALWAYS_SOFTWARE": "1"}, cwd, timeout, known)

    def _start(self, argv: list[str], env: dict[str, str] | None, cwd: str | None, timeout: float, known: "_Known") -> dict[str, Any]:
        with self.lock:
            if cwd and not Path(cwd).is_dir():
                raise ValueError(f"cwd {cwd!r} is not a folder")
            self._n += 1
            exited = self.rt / f"app{self._n}.exit"
            log = self.rt / f"app{self._n}.log"
            sh = self.rt / f"app{self._n}.sh"
            exports = "".join(f"export {k}={shlex.quote(str(v))}\n" for k, v in {**self._env(), **(env or {})}.items())
            sh.write_text(f"#!/bin/sh\n{exports}{shlex.join([*self._wall(str(cwd or self.home)), *argv])} > {shlex.quote(str(log))} 2>&1\necho $? > {shlex.quote(str(exited))}\n")
            sh.chmod(0o700)
            before = {c["id"] for c in self.screen.windows()}
            t0 = time.monotonic()
            self.screen.run(sh)
            new = gone = None
            while time.monotonic() - t0 < (timeout if gone else 2.5 * timeout):
                new = next((c for c in self.screen.windows() if c["id"] not in before), None)
                if new:
                    break
                if exited.exists() and gone is None:
                    gone = time.monotonic()
                # Exit code 0 may be a launcher that handed over to another process; anything else is a failure.
                if gone and time.monotonic() - gone > (4.0 if exited.read_text().strip() == "0" else 0.3):
                    break
                self._sleep(0.02)
            if not new:
                tail = log.read_text(errors="replace")[-600:] if log.exists() else ""
                how = f"exited with code {exited.read_text().strip()} before opening a window" if gone else f"opened no window within {time.monotonic() - t0:.0f}s"
                raise _Died(f"{Path(argv[0]).name} {how}." + (f" Its output:\n{tail}" if tail.strip() else ""))
            appeared = time.monotonic() - t0
            self._known, self._first = known, (new["id"], new["title"])
            self._window = self._window or new["id"]
            self._ready(before, t0 + max(timeout, appeared + 15.0), exited)
            self._learn()
            new = next((c for c in self.screen.windows() if c["id"] not in before), new)
            return {"window": new["title"] or new["app"], "appeared_s": round(appeared, 2), "ready_s": round(time.monotonic() - t0, 2), "blank": self._empty_window([c for c in self.screen.windows() if c["id"] == new["id"]])}

    def _learn(self) -> None:
        """If the first window went away by itself and another came, it was a splash screen: next time, wait it out."""
        if not self._first or not self._known:
            return
        now = {c["id"] for c in self.screen.windows()}
        if self._first[0] not in now and now:
            self._known.note(self._first[1])
            self._first = None
        elif self._touched:
            self._known.note(None)
            self._first = None

    def _ready(self, before: set[str], end: float, exited: Path) -> None:
        """Past the splash screen: a window is up, the picture holds still and the app has stopped loading."""
        # Most apps load bit by bit when they start. A list of threads that is a second old would miss half of it.
        self.pulse.LIST = 0.1
        try:
            self._loaded(before, end, exited)
        finally:
            del self.pulse.LIST

    def _loaded(self, before: set[str], end: float, exited: Path) -> None:
        w, h = self.wl.size
        # An app that waits for the disk or the GPU is still and idle too, but has drawn nothing yet.
        blank_until = min(end, time.monotonic() + 8.0 * self._slack())
        calm_since, disk = None, self.pulse.disk()
        still_since, was = time.monotonic(), None
        while time.monotonic() < end:
            f, moving = self.settle(None, react=0.05, quiet=0.05, cap=1.0)
            now = time.monotonic()
            if was is None or sight.changed_tiles(was.array(), f.array()).sum() > 3:
                still_since, was = now, f
            mine = [c for c in self.screen.windows() if c["id"] not in before]
            if not mine and exited.exists():
                return  # it came, it went, and nothing else will come
            small = all(c["rect"][2] * c["rect"][3] < 0.6 * w * h for c in mine)
            splash = all(re.search(r"splash|starting up|loading|searching for", str(c.get("title")), re.I) or str(c.get("title")) in self._known.splash for c in mine)
            blank = now < blank_until and self._empty_window(mine)
            read, disk = disk, self.pulse.disk()
            if now - still_since > (3.0 if self._known.plain else 8.0) and not (splash or blank or small):
                return  # drawn and unchanged for so long: what it still does, it does in the background
            if moving or splash or blank or self.pulse.awake() or disk - read > 65536 or self.busy():
                calm_since = None
            elif calm_since is None:
                calm_since = now
            # A small window on its own is a dialog or a splash screen. A splash screen's app is about to do more.
            elif now - calm_since >= (1.2 if small else 0.12 if self._known.plain else 0.5):
                return

    def busy(self, span: float = 0.06) -> bool:
        """
        True while an app on this desk has a thread that wants most of a CPU core, i.e. is still working on something.
        Waiting for a free core counts: on an overloaded machine a loading app gets only a small share, or none at all.
        """
        t0, a = self.pulse.read()
        line = self.pulse.queued()
        self._sleep(span)
        line &= self.pulse.queued()
        t1, b = self.pulse.read()
        dt = (t1 - t0) * 1e9
        for t in b.keys() & a.keys():
            ran, waited = (y - x for x, y in zip(a[t], b[t]))
            if ran + waited > 0.6 * dt and ran > 0.06 * dt or ran + waited == 0 and t in line:
                return True
        return False

    @staticmethod
    def _slack() -> float:
        """
        How much longer things may take because the machine has more to do than it has cores. It stretches the limits, not
        the steps: one that works is over as soon as it is over.
        """
        return min(4.0, max(1.0, os.getloadavg()[0] / (os.cpu_count() or 1)))

    def _arrived(self, x: float, y: float) -> bool:
        """
        Until no thread of the apps is at work any more, after the pointer came to where it is going to press. On a replay,
        False if something else is there by then. That the button lights up is fine.
        """
        end, calm = time.monotonic() + (0.03 if self._hums else 0.25 * self._slack()), 0
        while calm < 2 and time.monotonic() < end:
            calm = 0 if self.pulse.awake() else calm + 1
            time.sleep(0.003)
        x, y, now = int(x), int(y), self.wl.capture().array()
        if self._then is None:
            if routes.differs(self.last.array(), now, x, y):
                self._mark["lit"] = routes.look(now, x, y)
            return True
        read = None
        for _ in range(5):
            if self._held() != self._in:
                return False
            if not routes.differs(self.last.array() if read is None else read, now, x, y):
                return True
            if routes.replaced(self.glance, self.last.array(), now, x, y) and not routes.as_lit(self.glance, self.last.array(), now, self._then, x, y):
                return False
            read, now = now, self.wl.capture().array()  # reading takes a moment, so look whether that is still true
        return False

    def _heed(self, cap: float = 0.3) -> None:
        """Until the apps have dealt with the last movement: they woke up and went back to sleep, or never cared."""
        end, ran, asleep = time.monotonic() + cap * self._slack(), False, 0
        self.pulse.start()
        while time.monotonic() < end and asleep < (3 if ran else 5):
            self._sleep(0.004)
            if (load := self.pulse.load(0.008)) is not None:
                asleep = asleep + 1 if load < 0.05 and not self.pulse.awake() else 0
                ran = ran or not asleep

    def _empty_window(self, among: list[dict[str, Any]] | None = None) -> bool:
        """Whether a window is up that has not drawn anything yet."""
        a = self.last.array()
        for c in self.screen.windows() if among is None else among:
            x, y, w, h = c["rect"]
            part = a[max(0, y + 4):max(0, y + h - 4), max(0, x + 4):max(0, x + w - 4)]
            if min(part.shape[:2]) >= 3 * sight.TILE and sight.is_blank(part):
                return True
        return False

    def windows(self) -> list[str]:
        return [c["title"] or c["app"] or "untitled" for c in self.screen.windows()]

    # -- seeing -------------------------------------------------------------------------------------------------
    def settle(self, before: Frame | None, *, react: float = 0.25, quiet: float = 0.03, cap: float = 1.5, at: tuple[int, int] | None = None, small: float = 0.12, doubt: bool = False) -> tuple[Frame, bool]:
        """
        Watch the screen until it reacts and then holds still. Returns (frame, still_moving).

        Two signs together: no pixel changes, and the apps' threads are asleep. With both, 30 ms are enough. While an
        app is still computing it is given up to `cap`. An app that never sleeps is judged by the picture alone.
        `at` is where a click went. A button that only looks pressed has not answered yet, and gets `small` to do so.
        In `doubt`, no small change counts as the answer, wherever it is: pointing at a button also changes a status bar.
        """
        t0 = time.monotonic()
        prev = before or self.wl.capture()
        parr = prev.array()
        reacted, last_move, last_any = False, t0, 0.0
        same = 0  # looks in a row without a change that counts: on a stalled machine, time alone says nothing
        asleep = 0  # readings in a row
        hot: dict[tuple[int, int], int] = {}
        spot = None if at is None else (at[0] // sight.TILE, at[1] // sight.TILE)
        minor = True
        slow = max(quiet, 0.09)
        cap *= self._slack()
        self.pulse.start()
        while True:
            self._tick(0.003)
            f = self.wl.capture()
            arr = f.array()
            now = time.monotonic()
            t = sight.changed_tiles(parr, arr)
            n = int(t.sum())
            same += 1
            if n:
                last_any = now
                ys, xs = t.nonzero()
                keys = list(zip(ys.tolist(), xs.tolist()))
                for k in keys:
                    hot[k] = hot.get(k, 0) + 1
                if minor and (n > 40 or not doubt and (spot is None or any(abs(x - spot[0]) > 8 or abs(y - spot[1]) > 2 for y, x in keys))):
                    minor = False
                # Tiles that never stop (spinner, video, blinking caret) must not hold the step up forever. A few
                # tiles are only waited for while they are new, which a progress bar's are and a caret's are not.
                often = 4 if n <= 3 and reacted else 12
                if (now - t0 < 0.5 and often == 12) or any(hot[k] < often for k in keys):
                    last_move, same = now, 0
                reacted = True
            prev, parr = f, arr
            if (load := self.pulse.load()) is not None:
                asleep = asleep + 1 if load < 0.12 else 0
            calm = now - (last_move if reacted else t0)
            if same >= 3:
                if asleep >= 2 and not self._hums:
                    if calm >= (quiet if reacted else react) and (not minor or not reacted or now - t0 >= min(react, small)):
                        if not self.pulse.awake():
                            break
                        asleep = 0
                elif self._hums and calm >= (slow if reacted else react) and (not doubt or not minor or not reacted or now - t0 >= min(react, small)):
                    break
            if now - t0 >= cap:
                # Quiet to look at but never asleep: that is how this app is, so stop waiting for it to sleep.
                still = same >= 3 and calm >= slow
                self._hums = still
                self.last, self.restless = f, not still
                return f, not still
        if self._hums and asleep >= 2:
            self._hums = False
        self.last, self.restless = prev, now - last_any < quiet
        return prev, False

    def read_ahead(self) -> None:
        """Read the screen while the model is thinking, so the next text target is usually already known."""
        f = self.last
        if f is None or (self._bg and self._bg.is_alive()):
            return
        self._bg = threading.Thread(target=lambda: self.reader.words(f.array()), daemon=True)
        self._bg.start()

    def png(self, frame: Frame | None = None, region: list[int] | None = None) -> tuple[bytes, str]:
        f = frame or self.last or self.wl.capture()
        if frame is None:
            self.shown = f
        im = f.image()
        if region:
            x, y, w, h = (int(v) for v in region)
            x, y = max(0, min(im.width - 1, x)), max(0, min(im.height - 1, y))
            im = im.crop((x, y, min(im.width, x + max(8, w)), min(im.height, y + max(8, h))))
            k = min(4.0, 1200 / im.width, 900 / im.height)
            if k > 1:
                from PIL import Image

                im = im.resize((int(im.width * k), int(im.height * k)), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, "PNG", compress_level=1)
        if buf.tell() < 700_000:
            return buf.getvalue(), "image/png"
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=88)
        return buf.getvalue(), "image/jpeg"

    def look(self) -> Frame:
        self._online()
        self.last = self.wl.capture()
        return self.last

    def text(self, region: list[int] | None = None) -> list[dict[str, Any]]:
        ls = sight.lines(self.reader.words(self.look().array()))
        if region:
            x, y, w, h = region
            ls = [ln for ln in ls if x <= ln["x"] + ln["w"] / 2 < x + w and y <= ln["y"] + ln["h"] / 2 < y + h]
        return ls

    # -- targets ------------------------------------------------------------------------------------------------
    def _hits(self, text: str) -> list[dict[str, Any]]:
        return sight.find(self.reader.words(self.look().array()), text)

    def _pick(self, hits: list[dict[str, Any]], step: dict[str, Any]) -> dict[str, Any] | None:
        """The one label to act on, or None. Raises when several fit equally well."""
        top = [h for h in hits if h["sure"]]
        if step.get("near"):
            x, y = step["near"]
            by = sorted((math.hypot(h["x"] - x, h["y"] - y), i) for i, h in enumerate(top))
            if not by or by[0][0] > NEAR:
                return None
            if len(by) > 1 and by[1][0] - by[0][0] < 6:
                raise StepError(f"two \"{step.get('_t')}\" are equally near [{x},{y}]. Use coordinates.")
            return top[by[0][1]]
        # A toolbar icon that happens to look like "ok" is no second OK button.
        top = [h for h in top if h["clear"]] or top
        if not top:
            return None
        if step.get("nth"):
            top.sort(key=lambda h: (h["y"] // 8, h["x"]))
            n = int(step["nth"])
            return top[n - 1] if n <= len(top) else None
        top = [h for h in top if not h.get("gap")] or top  # "Log in" is there, so "Login" is another one
        if len(top) == 1:
            return top[0]
        if self._prev is not None:
            # A menu or dialog the previous step opened may repeat a label that was on screen all along. The new one is
            # meant, provided there is exactly one more than before and all the old ones are still where they were.
            old = [o for o in sight.find(self.reader.words(self._prev.array()), step["_t"]) if o["sure"]]
            new = [h for h in top if not any(abs(h["x"] - o["x"]) < 6 and abs(h["y"] - o["y"]) < 6 for o in old)]
            if len(new) == 1 and len(old) == len(top) - 1:
                return {**new[0], "new": True}
        where = ", ".join(f"[{h['x']},{h['y']}] in \"{h['line'][:40]}\"" for h in top[:6])
        raise StepError(f"\"{step.get('_t')}\" appears {len(top)} times: {where}. Use coordinates, or add near/nth.")

    @staticmethod
    def _suggest(hits: list[dict[str, Any]]) -> str:
        if not hits:
            return ""
        return ". Not clicked, but similar: " + ", ".join(f"\"{h['line'][:50]}\" @[{h['x']},{h['y']}]" for h in hits[:3])

    def locate(self, target: Any, step: dict[str, Any], timeout: float) -> tuple[float, float, str]:
        """Where to act. Text must match one whole label; anything less is reported with its position, never clicked."""
        spot, self._spot = self._spot, None
        # A label with a new value in it is another label. It is found by its exact text, in the window of that title.
        exact = bool(spot and spot.get("renamed"))
        if exact and isinstance(target, str) and target != " ".join(target.split()):
            raise StepError(f"{json.dumps(target)} has spaces in it that cannot be told apart on the screen")
        spot = spot if spot and "px" in spot and not spot.get("renamed") else None
        if isinstance(target, dict):
            x, y, note = self._alike(target["like"], step, timeout)
            if spot and routes.around(self.last.array(), spot, x, y) < routes.NEAR:
                raise StepError(f"what looks like it at [{x:.0f},{y:.0f}] is not where it was when this was remembered: everything around it is different")
            return x, y, note
        if not isinstance(target, str):
            x, y = float(target[0]), float(target[1])
            w, h = self.wl.size
            if not (0 <= x < w and 0 <= y < h):
                raise StepError(f"[{x:.0f},{y:.0f}] is outside the {w}x{h} screen")
            if spot and "move" in step:
                spot = None  # nothing goes in here, and what does next is checked by itself
            return self._as_before(spot, x, y, timeout) if spot else (x, y, "")
        if spot and "again" not in spot and "flat" not in spot and routes.same(self.last.array(), spot, *spot["xy"], share=0.97) and routes.around(self.last.array(), spot, *spot["xy"]) >= routes.NEAR:
            return *spot["xy"], f"@[{spot['xy'][0]},{spot['xy'][1]}]"  # the very same picture in the very same place
        start, slack = time.monotonic(), self._slack()
        end = start + timeout
        st = {**step, "_t": target}
        amb: StepError | None = None
        odd = ""
        still_since = start
        while True:
            hits: list[dict[str, Any]] = []
            try:
                hits = self._hits(target)
                amb = None
                h = self._pick(hits, st)
                # A blurry read may sharpen, or the real label may be about to appear: give an exact match a moment.
                if h and h["score"] < 0.95 and time.monotonic() - start < min(1.0, timeout / 2):
                    h = None
                if h and spot and not self._same_face(spot, h["x"], h["y"]):
                    odd, h = f"\"{target}\" is there @[{h['x']},{h['y']}], but it does not look the way it did when this was remembered", None
                if h and exact and h["text"].split() != target.split():  # a file name in other capitals is another file
                    odd, h = f"what is there @[{h['x']},{h['y']}] reads \"{h['line'][:50]}\", and not exactly \"{target}\"", None
                if h:
                    note = "" if h["score"] >= 0.95 else f" (read as \"{h['line'][:50]}\")"
                    if h.get("new"):
                        note += " (the one that just appeared)"
                    return h["x"], h["y"], f"@[{h['x']},{h['y']}]{note}"
            except StepError as exc:
                amb = exc
            self._fit()
            now = time.monotonic()
            # Nothing has moved for a while and the app is idle: waiting longer cannot help, unless asked to.
            hope = ((1.0 if "timeout" in step else 0.5) if step.get("optional") else 1.5) * slack
            if spot:
                hope = max(hope, 2.5 * slack)  # a replay, and last time it was there
            if "timeout" in step and not step.get("optional"):
                hope = timeout
            if (self._then or {}).get("skipped"):  # nor was it there last time, and what comes next is checked by itself
                hope = 0.3 * slack
            hopeless = now - still_since > hope and not self.busy()
            if now >= end or hopeless:
                if odd and not amb:
                    raise StepError(odd)
                if not amb and (like := [h for h in hits if h["alike"]]):  # neither skipped nor taken for the end of a repeat
                    raise StepError(f"\"{target}\" may be what reads \"{like[0]['line'][:50]}\" @[{like[0]['x']},{like[0]['y']}], but that is not certain. Use its coordinates if it is")
                raise amb or NotThere(f"\"{target}\" is not visible on screen (waited {now - start:.1f}s){self._suggest(hits)}")
            if self._until_change(min(0.25, max(0.05, end - now))):
                still_since = time.monotonic()

    def _same_face(self, spot: dict[str, Any], x: float, y: float) -> bool:
        """Whether a label found by its text is the control it was: it looks the same, or all around it does."""
        a = self.last.array()
        for cx, cy in ((int(x), int(y)), tuple(spot["xy"])):  # the middle of a label may be read a few pixels off
            if abs(cx - x) > 6 or abs(cy - y) > 6:
                continue
            h, w = spot["px"].shape[:2]
            x0, y0 = max(0, cx + spot["dx"] - 6), max(0, cy + spot["dy"] - 6)
            for hx, hy, _ in sight.find_like(a[y0:y0 + h + 12, x0:x0 + w + 12].copy(), spot["px"])[:1]:
                cx, cy = x0 + hx - w // 2 - spot["dx"], y0 + hy - h // 2 - spot["dy"]
                if "again" in spot or routes.around(a, spot, cx, cy) >= routes.NEAR:
                    return True
            if routes.around(a, spot, cx, cy, more=True) >= routes.SAID:
                return True
        return False

    def _wait_for(self, find: Any, timeout: float, patient: bool, what: str, hope: float = 0.6) -> Any:
        """What `find(picture)` gives, as soon as it gives something. Gives up early on a screen where nothing goes on."""
        start = still = time.monotonic()
        hope *= self._slack()
        self.look()
        while True:
            if hit := find(self.last.array()):
                return hit
            now = time.monotonic()
            if now - start >= timeout or (not patient and now - still > hope and not self.busy()):
                raise NotThere(f"{what} (waited {now - start:.1f}s)")
            was = self.last
            self._until_change(min(0.1, max(0.02, start + timeout - now)))
            self.look()
            if sight.changed_tiles(was.array(), self.last.array()).any():
                still = time.monotonic()

    def _alike(self, box: list[int], step: dict[str, Any], timeout: float) -> tuple[float, float, str]:
        x, y, w, h = (int(v) for v in box)
        px = self._pics.get((x, y, w, h))
        if px is None:
            px = (self.shown or self.last).array()[y:y + h, x:x + w].copy()
        if min(px.shape[:2]) < 6 or routes._contrast(px) < 4:
            raise StepError(f"there is nothing to go by at {box} in your last screenshot, only one flat colour")
        rare = bool((self._then or {}).get("skipped"))
        hits = self._wait_for(lambda a: sight.find_like(a, px), timeout, "timeout" in step and not rare, f"nothing on screen looks like {box} of your last screenshot", hope=0.3 if rare else 0.6)
        if step.get("near"):
            nx, ny = step["near"]
            hits = sorted(hits, key=lambda q: math.hypot(q[0] - nx, q[1] - ny))[:1]
        elif step.get("nth"):
            hits = sorted(hits, key=lambda q: (q[1] // 8, q[0]))[int(step["nth"]) - 1:][:1]
            if not hits:
                raise NotThere(f"fewer than {step['nth']} places look like {box}")
        if len(hits) > 1:
            raise StepError(f"{len(hits)} places look like {box}: {', '.join(f'[{a},{b}]' for a, b, _ in hits[:8])}. Add near or nth.")
        self._used[x, y, w, h] = px
        return hits[0][0], hits[0][1], f"@[{hits[0][0]},{hits[0][1]}]"

    def _as_before(self, spot: dict[str, Any], x: float, y: float, timeout: float, stay: bool = False) -> tuple[float, float, str]:
        """
        For a replayed step: the place, once it and what is around it look the way they did. Never a place that looks like
        something else. `stay`: it may not have moved either.
        """
        start = time.monotonic()

        def find(a: Any) -> Any:
            if routes.same(a, spot["wide"] if "flat" in spot else spot, x, y, 0.6 if "flat" in spot else 0.9) and routes.around(a, spot, x, y) >= routes.NEAR:
                return x, y, ""
            if "flat" in spot:
                return None
            late = time.monotonic() - start
            if late > 0.25:
                # A field may hold another value, drawn on the same ground and with the same things around it. Anything
                # else may be lit up or not, but must still say what it said.
                now = routes.cut(a, spot, x, y)
                if spot.get("field") and now.size and abs(routes.ground(now) - routes.ground(spot["px"])).max() <= 28 and routes.around(a, spot, x, y, hole=True) >= routes.FIELD:
                    return x, y, ""
                if routes.around(a, spot, x, y, more=True) >= routes.SAID and routes.says(self.reader, spot["wide"], None) == routes.says(self.reader, spot["wide"], routes.cut(a, spot["wide"], x, y)) != "":
                    return x, y, ""
            if late > 0.35 and not stay:
                hits = sight.find_like(a, spot["px"], 0.93)
                if len(hits) == 1:
                    cx, cy = hits[0][0] - spot["px"].shape[1] // 2 - spot["dx"], hits[0][1] - spot["px"].shape[0] // 2 - spot["dy"]
                    if routes.around(a, spot, cx, cy) >= routes.NEAR:
                        return cx, cy, f"(moved from [{x:.0f},{y:.0f}] to [{cx},{cy}])"
            return None

        return self._wait_for(find, timeout, bool(spot.get("fresh")), f"[{x:.0f},{y:.0f}] does not look the way it did when this was remembered", hope=2.0)

    def _front(self) -> dict[str, Any] | None:
        """The window that has the keyboard."""
        all_ = self.screen.windows()
        self._tabs |= {c["id"] for c in all_ if _BROWSER.search(str(c["title"]))}
        w = next((c for c in all_ if c.get("focused")), None)
        self._in = w["id"] if w else None
        return {"app": str(w["app"])[:80], "title": str(w["title"])[:120], "size": [int(v) for v in w["rect"][2:4]]} if w else None

    def _aim(self, mark: dict[str, Any], then: dict[str, Any] | None, blind: bool = False) -> bool:
        """
        Just before input goes in: which window it goes to, and for a replay, that it is the window it was. A place that
        was compared already may be in one of the same size with another title. For input that is `blind`, such as a key,
        the title is all there is to go by. False if that window came to the front only now: then what was found before is
        of another one.
        """
        waited = False
        end = time.monotonic() + AIM * self._slack()
        blind = blind or bool((then or {}).get("renamed"))
        name = lambda w: re.sub(r"(?<![\w*•●✱])[*•●✱]+|[*•●✱]+(?![\w*•●✱])", "", w["title"]).strip()  # noqa: E731  (unsaved changes)
        while True:
            mark["win"] = now = self._front()
            was = (then or {}).get("win")
            if not was or now and now["app"] == was["app"] and (name(now) == name(was) or not blind and max(abs(a - b) for a, b in zip(now["size"], was["size"])) <= 2):
                return not waited
            waited = True
            if time.monotonic() > end:
                raise StepError(f"the window in front is \"{now['title'] or now['app'] if now else 'none'}\", and when this was remembered it was \"{routes.clean(was['title'] or was['app'])}\"")
            self._until_change(0.1)
            self.look()

    def _sure(self, place: Any, mark: dict[str, Any]) -> Any:
        """What `place()` finds, in the window that is meant. If that one came to the front only later, it is looked up again."""
        end, n = time.monotonic() + 1.5 * self._slack(), 0
        while True:
            got, n = place(), n + 1
            if self._aim(mark, self._then) and self._fresh(mark) or n == 4 and self._then is None:  # a video never stops
                return got
            if n >= 4 and time.monotonic() > end:
                raise StepError("the window in front, or the place itself, keeps changing")
            self._tick(0.01 if self._then is None else 0.03)

    def _press(self, place: Any, mark: dict[str, Any], **how: Any) -> tuple[float, float, str]:
        """Finds the place, goes there with the pointer, and clicks if it is still that place."""
        back = self.wl.pos
        for n in range(3):
            if n and back:  # look again without the pointer on it
                self.wl.move(*back)
                self._heed()
                self.look()
            x, y, note = self._sure(place, mark)
            self._field = x, y, routes.strip(self.last.array(), x, y)
            if self.wl.click(x, y, heed=lambda: self._arrived(x, y), **how) is not False:  # noqa: B023
                return x, y, note
        raise StepError("it turns into something else when the pointer gets there")

    def _fresh(self, mark: dict[str, Any]) -> bool:
        """Whether the place still looks the way it did when it was found: finding it takes time, and apps do not wait."""
        was, self.last = self.last.array().astype("i2"), self.wl.capture()
        now = self.last.array()
        for x, y in (mark["xy"], mark.get("to_xy", mark["xy"])):
            if self._then is not None:
                if routes.differs(was, now, x, y):
                    return False
                continue
            part = (slice(max(0, y - 10), y + 10), slice(max(0, x - 30), x + 30), slice(0, 3))
            if (abs(was[part] - now[part]) > 24).any(axis=2).mean() > 0.06:  # more than a blinking caret
                return False
        return True

    def _place(self, val: Any, st: dict[str, Any], timeout: float, mark: dict[str, Any], lit: bool = False) -> tuple[float, float, str]:
        self._spot = self._then
        x, y, note = self.locate(val, st, timeout)
        if lit:
            self._lit(x, y)
        self._ref = self.last
        self._noted(mark, x, y)
        return x, y, note

    def _held(self) -> Any:
        return next((c["id"] for c in self.screen.windows() if c.get("focused")), None)

    def _still(self, window: Any, done: str, look: bool = True) -> None:
        """On a replay, before each further part of the same input: what came before may have opened or closed a window."""
        if self._then is None:
            return
        if look:
            self.settle(self.last, react=0.1, quiet=0.03, cap=0.6)
        if self._held() != window:
            raise StepError(f"another window came to the front after {done}")

    def _lit(self, x: float, y: float) -> None:
        """Apps switch buttons on and off a moment after a change, FreeCAD for one 0.3 s later. A pale one gets that long."""
        while (left := self._input_at + 0.45 * self._slack() - time.monotonic()) > 0 and sight.faded(self.last.array(), x, y):
            self._until_change(min(0.1, left))
            self.look()

    def _tick(self, sec: float) -> None:
        """Sleep while waiting for something on the screen. Inside a `repeat` its time limit counts, whatever is waited for."""
        if self._due is not None and time.monotonic() > self._due:
            raise StepError("the time for all rounds is up. Give a longer timeout if it should go on")
        self._sleep(sec)

    def _until_change(self, limit: float) -> bool:
        a = self.last.array() if self.last else None
        end = time.monotonic() + limit
        while time.monotonic() < end:
            self._tick(0.03)
            f = self.wl.capture()
            if a is None or int(sight.changed_tiles(a, f.array()).sum()) > 0:
                return True
        return False

    # -- doing --------------------------------------------------------------------------------------------------
    def do(self, steps: list[dict[str, Any]], spots: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """`spots`: for a replay, what each step looked like when it was remembered."""
        check_steps(steps)
        with self.lock:
            t0 = time.monotonic()
            self._online()
            wins = self.screen.windows()
            start = self._ref = self.look()
            self._prev = self._at = None
            self._were = set()
            notes: list[str] = []
            done, error, moving = 0, None, False
            took: list[float] = []
            self.snaps = []
            self._paused = None
            self._gap = False
            for i, st in enumerate(steps, 1):
                t1 = time.monotonic()
                said = _brief({**st, "type": "(hidden)"} if spots and spots[i - 1].get("hide") else st)
                try:
                    try:
                        was = spots[i - 1] if spots else None
                        note, moving = self._one(st, last=i == len(steps), blind=_blind(steps[i]) if i < len(steps) and not (spots and "px" in spots[i]) else 0, then=was)
                        if i < len(steps):
                            self._missed(was, steps[i], spots[i] if spots else None)
                    finally:
                        took.append(round(time.monotonic() - t1, 3))
                    if note:
                        notes.append(f"{i}. {note}")
                    done = i
                except WaylandError as exc:
                    # Whether the step got through is unknown, so it is reported and not repeated.
                    error = f"Step {i} of {len(steps)} ({said}) was cut off: {exc}. Check the screen before repeating it."
                    try:
                        self.look()
                    except (WaylandError, OSError):
                        error += " The desk is not answering right now; try desk_see in a few seconds."
                    break
                except StepError as exc:
                    error = f"Stopped at step {i} of {len(steps)} ({said}): {exc}"
                    break
            working = False
            if not error:
                self.last, moving = self.settle(self._ref, react=0.3, quiet=0.06, cap=2.0, at=self._at)
                # A still picture is not proof: the app may be computing before it redraws.
                for _ in range(4):
                    working = self.busy()
                    if not working:
                        break
                    self.last, moving = self.settle(self.last, react=0.3, quiet=0.1, cap=1.5)
            after = self.screen.windows()
            self._front()
            a0, a1 = {c["id"]: c for c in wins}, {c["id"]: c for c in after}
            box = sight.tiles_bbox(sight.changed_tiles(start.array(), self.last.array()), self.last.w, self.last.h)
            res = {
                "ok": error is None,
                "done": done,
                "total": len(steps),
                "error": error,
                "notes": notes,
                "seconds": round(time.monotonic() - t0, 2),
                "took": took,
                "changed": list(box) if box else None,
                "still_moving": moving or self.restless,
                "working": working,
                "opened": [c["title"] or c["app"] for a, c in a1.items() if a not in a0],
                "closed": [c["title"] or c["app"] for a, c in a0.items() if a not in a1],
            }
            self.read_ahead()
            return res

    def _one(self, st: dict[str, Any], *, last: bool, blind: int = 0, then: dict[str, Any] | None = None, into: list[dict[str, Any]] | None = None) -> tuple[str, bool]:
        """`then`: what this step looked like last time. `into`: where to note what it looks like now, if not in the trail."""
        verb = next(v for v in VERBS if v in st)
        was = self.last
        titles = {(c["id"], c["title"]) for c in self.screen.windows()}
        self._used = {}
        if self._first:
            self._learn()
        mark = self._mark = {"step": st, "before": sight.thumb(was.array())}
        self._spot, self._then, self._pics = then, then, (then or {}).get("pics") or {}
        try:
            r = self._act(verb, st[verb], st, last, mark, blind)
        except NotThere as exc:
            if not st.get("optional"):
                raise
            r = f"{_brief({**st, 'type': '(hidden)'} if (then or {}).get('hide') else st)} skipped, not there", False
            mark["skipped"] = True
        finally:
            self._prev, self._were = was, titles
        mark["after"] = sight.thumb(self.last.array())
        if self._used:
            mark["pics"], self._used = self._used, {}
        self._mark = mark  # not that of the last step inside a `repeat`
        if into is not None:
            into.append(mark)
        elif not self._lost:
            self.trail.append(mark)
            if len(self.trail) > 2 * routes.MAX_STEPS:  # too long to be kept, so there is no point in collecting pictures
                self.trail, self._lost = [], True
        if not (verb == "wait" and isinstance(st[verb], (int, float))):
            self._paused = None
        return r

    def _missed(self, was: dict[str, Any] | None, st: dict[str, Any], next_: dict[str, Any] | None) -> None:
        """On a replay, something optional that came last time stayed away. Raises if the next step would go in blindly."""
        if self._mark.get("gone") or self._mark.get("skipped") and not (was or {}).get("skipped"):
            self._gap = True
        elif "px" in (was or {}) and "move" not in self._mark["step"]:
            self._gap = False  # this one was compared with the screen, so all is as it was. A wait or hovering shows nothing
        if was is not None and self._gap and "px" not in (next_ or {}) and _blind(st):
            raise StepError("it was there last time, and the next step counts on it")

    def _repeat(self, inner: list[dict[str, Any]], st: dict[str, Any], mark: dict[str, Any], then: dict[str, Any] | None) -> str:
        self._due, gap = time.monotonic() + self._limit(st, 60.0), self._gap
        try:
            r = self._rounds(inner, st, mark, None if then is None else then.get("inner") or [])
            if then is not None and mark.get("off") and not then.get("off"):
                mark["gone"] = True  # what comes after the repeat may count on it
            return r
        finally:
            self._due, self._gap = None, gap

    def _rounds(self, inner: list[dict[str, Any]], st: dict[str, Any], mark: dict[str, Any], was: list[dict[str, Any]] | None) -> str:
        """Goes round until the text shows, the count is reached, or there is nothing left for the first step to act on."""
        times, until = int(st.get("times", 500 if "until" in st else 100)), st.get("until")
        n = 0
        while n < times:
            if until and (self._titled(until) or any(h["score"] >= 0.88 or h["sure"] for h in self._hits(until))):
                return f"{n} rounds, then \"{until}\" showed"
            first: list[dict[str, Any]] = []
            if was is not None and len(was) < len(inner):
                raise StepError("last time there was nothing to repeat, so there is nothing to check these steps against")
            off, self._gap, mark["off"] = mark.get("off", False), False, False
            for k, q in enumerate(inner):
                try:
                    self._tick(0)
                    # The first round starts from what it started from. Later ones find other things around each control.
                    before = was[k] if was else None
                    self._one(q, last=False, then=before if n == 0 or before is None else before | {"again": True}, into=first)
                    # Whether something stayed away in the last round, with nothing after it that shows where things are.
                    mark["off"] = bool(first[-1].get("skipped")) or mark["off"] and ("spot" not in first[-1] or "move" in q)
                    if k + 1 < len(inner):
                        self._missed(before, inner[k + 1], was[k + 1] if was else None)
                except NotThere as exc:
                    if k == 0 and n and not until:
                        mark["off"] = off  # this round did not take place, so it is the one before that counts
                        return f"{n} rounds, then nothing was left for {_brief(q)}"
                    raise StepError(f"round {n + 1}, step {k + 1}: {exc}") from None
                except StepError as exc:
                    raise StepError(f"round {n + 1}, step {k + 1}: {exc}") from None
            if n == 0:
                mark["inner"] = first
            n += 1
        if until:
            raise StepError(f"\"{until}\" did not show in {n} rounds")
        return f"{n} rounds"

    def _noted(self, mark: dict[str, Any], x: float, y: float, typing: bool = False) -> None:
        """What the place of this step looks like, just before the input goes in."""
        a = self.last.array()
        mark["xy"], mark["spot"] = [int(x), int(y)], routes.look(a, x, y)
        if self._paused is not None and not routes.same(self._paused.array(), mark["spot"], x, y):
            mark["fresh"] = True  # it was not there before the wait, so the wait was for this

    def _limit(self, st: dict[str, Any], usual: float) -> float:
        return float(st.get("timeout", usual)) * self._slack()

    def _act(self, verb: str, val: Any, st: dict[str, Any], last: bool, mark: dict[str, Any], blind: int = 0) -> tuple[str, bool]:
        timeout = self._limit(st, 5.0)
        self._touched |= verb not in ("wait", "wait_gone", "wait_file", "snap")
        self._ref, self._at = self.last, None
        note = ""
        if verb in ("click", "move"):
            place = lambda: self._place(val, st, timeout, mark, verb == "click")  # noqa: E731
            if verb == "click":
                x, y, note = self._press(place, mark, button=st.get("button", "left"), count=int(st.get("count", 1)), mods=tuple(st.get("mods") or ()))
                self._at = (int(x), int(y))
            else:
                x, y, note = self._sure(place, mark)
                self.wl.move(x, y)
            note = f"{verb} {json.dumps(val, ensure_ascii=False)} {note}" if note else ""
        elif verb == "type":
            if "at" in st:
                x, y, note = self._press(lambda: self._place(st["at"], st, timeout, mark), mark)
                window = self._in  # from the same reading as the title that was compared
                self.settle(self.last, react=0.04, quiet=0.0, cap=0.6)
                self._ref = self.last
                note = f"typed at {json.dumps(st['at'], ensure_ascii=False)} {note}" if note else ""
            else:
                self._aim(mark, self._then, blind=True)
                window = self._in
            empty = self.last
            if st.get("clear"):
                for k in ("ctrl+a", "BackSpace"):
                    self._still(window, "the click", look=False)
                    self.wl.key(k)
            text, enter = (val[:-1], True) if val.endswith("\n") and not st.get("enter") else (val, bool(st.get("enter")))
            if text:
                parts = re.findall(r"[^\n]*\n|[^\n]+", text) if self._then is not None else [text]
                for n, part in enumerate(parts):
                    self._still(window, f"line {n} of the text" if n else "the click", look=n > 0)
                    self.wl.type(part)
                self._input_at = time.monotonic()
                # Whatever Enter does, first see what the text looks like: only text that can be read may be remembered.
                # On a replay that is known already, and typing what was there before shows no change to wait for. Enter is
                # another matter: a dialog that the text itself brings up must have had the time to come.
                self.settle(self._ref, react=0.3 * self._slack() if self._then is None or enter else 0.1, quiet=0.03, cap=0.8)
                spots = [(*self._field, False)] if self._field else [(x, y, routes.strip(empty.array(), x, y), line) for x, y, line in routes.places(empty.array(), self.last.array())]
                mark["strips"] = [(routes.squeeze(was), routes.squeeze(routes.strip(self.last.array(), x, y)), line) for x, y, was, line in spots]
                self._ref = self.last
            if enter:
                self._still(window, "the text", look=False)
                self.wl.key("Return")
            elif text and not last:
                return note, False  # settled just now
        elif verb == "key":
            self._field = None
            self._aim(mark, self._then, blind=True)
            times = int(st.get("times", 1))
            window = self._in
            for n in range(times):
                self._tick(0)
                if n:
                    self._still(window, f"{n} of {times} presses", look=val.rpartition("+")[2] not in _STAYS)
                self.wl.key(val)
        elif verb == "snap":
            if len(self.snaps) >= MAX_SNAPS:
                raise StepError(f"at most {MAX_SNAPS} pictures per call")
            self.settle(self.last, react=0.1, quiet=0.06, cap=1.5)
            self.snaps.append((len(self.snaps) + 1, self.png(self.last, None if val is True else val)))
            return f"picture {len(self.snaps)}", False
        elif verb == "repeat":
            return self._repeat(val, st, mark, self._then), False
        elif verb == "copy":
            self._aim(mark, self._then, blind=True)
            return self._copy(val, str(st.get("keys", "ctrl+c")), self._limit(st, 1.5)), False
        elif verb == "scroll":
            x, y, _ = self._sure(lambda: self._place(val, st, timeout if self._then else 0, mark), mark)
            mark["spot"]["field"] = True  # what is there scrolls away, and need not be the same
            self.wl.scroll(x, y, dy=int(st.get("dy", 0)), dx=int(st.get("dx", 0)))
        elif verb == "drag":
            pts = [self.locate(p, {}, 0)[:2] for p in (val if self._then is None else ())] or [tuple(p) for p in val]

            def ends() -> None:
                if self._then and "px" in self._then:
                    self._as_before(self._then, *pts[0], timeout, stay=True)
                    if self._then.get("to"):
                        self._as_before(self._then["to"], *pts[-1], timeout, stay=True)
                self._noted(mark, *pts[0])
                mark["to_xy"] = [int(v) for v in pts[-1]]
                mark["to"] = routes.look(self.last.array(), *pts[-1])

            self._sure(ends, mark)
            self.wl.drag(pts, button=st.get("button", "left"), mods=tuple(st.get("mods") or ()), heed=self._heed)
        elif verb == "wait":
            if isinstance(val, (int, float)):
                if self._paused is None:
                    self._paused = self.last
                return self._pause(val / 1000, then=(self._spot or {}).get("then")), False
            return self._wait_text(val, self._limit(st, 2.0 if st.get("optional") else 15.0), "timeout" not in st), False
        elif verb == "wait_gone":
            end = time.monotonic() + self._limit(st, 15.0)
            while self._titled(val, whole=True) or any(h["score"] >= 0.88 or h["sure"] for h in self._hits(val)):
                if time.monotonic() >= end:
                    raise StepError(f"\"{val}\" is still on screen")
                self._until_change(0.5)
            return "", False
        elif verb == "wait_file":
            return self._wait_file(val, self._limit(st, 15.0)), False
        elif verb == "focus":
            w = [c for c in self.screen.windows() if val.lower() in f"{c['title']} {c['app']}".lower()]
            exact = [c for c in w if val.lower() in (c["title"].lower(), c["app"].lower())]
            w = exact if len(exact) == 1 else w
            if len(w) > 1:
                raise StepError(f"{len(w)} windows match {val!r}: {'; '.join(c['title'] or c['app'] for c in w)}. Use more of the title.")
            if not w:
                raise StepError(f"no window matches {val!r}. Open: {', '.join(self.windows()) or 'none'}")
            try:
                self.screen.focus(w[0]["id"])
            except (RuntimeError, OSError) as exc:
                raise StepError(f"could not focus \"{w[0]['title'] or w[0]['app']}\": {exc}") from None
        self._input_at = time.monotonic()
        if last:
            return note, False  # the caller does the final, longer settle
        quick = verb in ("type", "key", "move")
        if verb in ("click", "key", "type"):
            self._fit()
        # The next step may aim at a place that only this one brings up, with nothing to tell whether it is there yet.
        wary = blind and verb in ("click", "key")
        react = 0.10 if quick else 0.25
        far = bool(wary and blind == 2)
        if far:  # a page that is still on its way looks like one where the click did nothing
            react = 0.25 * self._slack()
        quiet = 0.03 if not wary else 0.06 * self._slack() if far else 0.06  # a menu closes, and only then a dialog opens
        _, moving = self.settle(self._ref, react=react, quiet=quiet, cap=0.8 if quick else 1.5, at=self._at, small=react if far else 0.12, doubt=far and self._then is None)
        return note, moving

    def _copy(self, what: str, keys: str, timeout: float) -> str:
        """Exact text out of the app through the desk's clipboard, where reading pixels could get a digit wrong."""
        if what == "all":
            self.wl.key("ctrl+a")
            self._sleep(0.05)
        n = self.wl.clip_serial
        self.wl.key(keys)
        end = time.monotonic() + timeout
        while self.wl.clip_serial == n:
            if time.monotonic() >= end:
                raise StepError(f"{keys} copied nothing. Is something selected? Terminals need \"keys\": \"ctrl+shift+c\"")
            self._sleep(0.02)
            self.wl.sync()
        try:
            text = self.wl.clipboard()
        except (TimeoutError, ValueError) as exc:
            raise StepError(f"copying failed: {exc}") from exc
        if text is None:
            raise StepError("what was copied is not text")
        more = f" (first 8000 of {len(text)} characters)" if len(text) > 8000 else ""
        return f"copied{more}: {text[:8000]}"

    def _titled(self, text: str, *, whole: bool = False) -> dict[str, Any] | None:
        """The window with this in its title. A desk draws no title bars, so a title is never in the picture."""
        want = re.escape(text.strip().lower())
        pat = re.compile(rf"\s*{want}\s*" if whole else rf"(?<!\w){want}(?!\w)")
        return next((c for c in self.screen.windows() if (pat.fullmatch if whole else pat.search)(str(c["title"]).lower())), None)

    def _wait_text(self, text: str, timeout: float, hasty: bool = False) -> str:
        """
        Only looks, so any line or window title that contains the text counts. Text that was there before the step this
        wait follows, such as a name still in the field it was typed in, counts once nothing else seems to come.
        """
        start = still = time.monotonic()
        end = start + timeout
        slack = self._slack()
        fits = lambda f: [h for h in sight.find(self.reader.words(f.array()), text) if h["score"] >= 0.88 or h["sure"]]  # noqa: E731
        old = fits(self._prev) if self._prev is not None else []
        while True:
            w = self._titled(text)
            if w:
                self.look()
            if w and not self._empty_window([w]) and ((w["id"], w["title"]) not in self._were or time.monotonic() - still > 0.6 * slack):
                self.settle(self.last, react=0.05, quiet=0.05, cap=1.5)
                return f"window \"{w['title']}\" is open"
            hits = [h for h in self._hits(text) if h["score"] >= 0.88 or h["sure"]]
            new = [h for h in hits if not any(abs(h["x"] - o["x"]) < 6 and abs(h["y"] - o["y"]) < 6 for o in old)]
            now = time.monotonic()
            if new or hits and (now - still > 0.6 * slack and not self.busy() or now >= min(end, start + 2.0 * slack)):
                return f"\"{text}\" visible @[{(new or hits)[0]['x']},{(new or hits)[0]['y']}]"
            left = end - now
            if left <= 0 or (hasty and now - still > 5.0 * slack and not self.busy() and not self._empty_window()):
                raise NotThere(f"\"{text}\" did not appear within {now - start:.0f}s{self._suggest(self._hits(text)).replace('Not clicked, but similar', 'Similar')}")
            if self._until_change(min(0.25, left)):
                still = time.monotonic()

    def _pause(self, sec: float, then: Any = None) -> str:
        """
        Wait, but not past the point where the picture is still and the app has nothing left to do. A long wait is for
        something slow, and work on the GPU or a server looks idle from here: it ends early only after a change.
        `then`, for a replay: what the screen looked like when this wait was over last time.
        """
        t0 = time.monotonic()
        start = self.last
        if sec <= 2:  # padding: over as soon as the app sleeps
            if then is not None and not self.restless and routes.alike(sight.thumb(self.look().array()), then):
                return ""
            while (left := t0 + sec - time.monotonic()) > 0:
                _, mv = self.settle(self.last, react=min(0.1, left), quiet=0.08, cap=max(0.05, min(1.0, left)))
                if not mv and not self.busy() and not self._empty_window():
                    break
            return ""
        need = 2.0 * self._slack()
        calm = t0
        if then is not None and routes.alike(sight.thumb(start.array()), then):
            then = None  # it looks that way already, so that says nothing
        while (left := t0 + sec - time.monotonic()) > 0:
            f = self.last
            _, mv = self.settle(f, react=min(0.45, left), quiet=0.1, cap=max(0.05, min(2.0, left)))
            moved = f is None or bool((sight.changed_tiles(f.array(), self.last.array())).any())
            now = time.monotonic()
            if mv or self.busy():
                calm = now
            elif then is not None and routes.alike(sight.thumb(self.last.array()), then):
                return ""
            elif moved:
                calm = now
            elif now - calm >= need and not (sec > 4 and start and not sight.changed_tiles(start.array(), self.last.array()).any()) and not self._empty_window():
                return f"wait ended after {now - t0:.1f}s: screen still and app idle"
        return ""

    def _fit(self) -> None:
        if self.screen.kind == "hyprland":
            self.screen.windows()

    def _wait_file(self, path: str, timeout: float) -> str:
        p = Path(path).expanduser()
        end, prev, since, work = time.monotonic() + timeout, None, 0.0, None
        by: list[int] = []
        while time.monotonic() < end:
            try:
                s = p.stat()
                cur = (s.st_size, s.st_mtime_ns)
                now = time.monotonic()
                if cur != prev:
                    prev, since, work = cur, now, None
                elif s.st_size and now - since >= 0.06:
                    # Some apps never close a file they work on. Only a long rest tells those from one still being written.
                    held = sorted(self.pulse.writers(p, self.screen.everyone()))
                    if held and held != by:  # handed on to another process, which has only begun
                        by, since, work = held, now, None
                        continue
                    if held:
                        spent = self.pulse.spent(held)
                        work = work or (now, spent)
                    if not held or now - since > (10.0 if self.busy() or spent - work[1] > 0.05 * (now - work[0]) else 3.0):
                        return ", ".join(q for q in (f"{p} ready", facts.about(p), f"{s.st_size} bytes") if q) + (", but the app still has it open for writing" if held else "")
            except OSError:
                prev = None
            self._tick(0.2 if work else 0.02)
        raise StepError(f"{p} was not written within {timeout:.0f}s")

    # -- muscle memory ------------------------------------------------------------------------------------------
    def remember(self, name: str) -> dict[str, Any]:
        with self.lock:
            if self.profile != "clean":
                raise ValueError("not kept: only jobs on a clean desk are remembered, never ones with your own settings or logins")
            if self.opened != 1:
                raise ValueError("not kept: only jobs with one app on the desk are remembered")
            if self._lost:
                raise ValueError(f"not kept: more than {routes.MAX_STEPS} steps")
            routes.check(name, self.app, self.trail, browser=self.browser)
            self._only_local()
            return routes.save(name, self.app, self.wl.size, self.trail, browser=self.browser)

    def untouched(self, app: str, size: list[int]) -> bool:
        """Whether this desk is as good as new for a replay: this app was opened, and nothing else has happened since."""
        plain = lambda s: s.strip().rstrip("/") if "://" in s else re.sub(r"^\S*/", "", s.strip()).lower()  # noqa: E731
        return self.profile == "clean" and self.opened == 1 and not self.trail and not self._touched and list(self.wl.size) == list(size) and plain(self.app) == plain(app)

    def replay(self, r: dict[str, Any], values: Any = None) -> dict[str, Any]:
        """Do a remembered job on this desk, whose app has just been opened."""
        steps, spots = routes.fill(r, values)
        res = self.do(steps, spots)
        if res["ok"]:
            routes.used(r)
        else:
            res["left"] = [{**st, "type": "(hidden)"} if was.get("hide") else st for st, was in zip(steps, spots)][res["done"]:]
        return res

    def _only_local(self) -> None:
        """
        Raises if a page from elsewhere was open on this desk. What the desk was started with does not tell: a page can
        lead anywhere. The browser's own history does, and is complete once the browser has ended.
        """
        seen = {str((q.get("win") or {}).get("app", "")) for t in self.trail for q in (t, *t.get("inner", ()))} | {self.app} | {str(c["app"]) for c in self.screen.windows()}
        if not self.browser:
            if any(_BROWSER.search(a) or _WEB.search(a) for a in seen):
                raise ValueError("not kept: only for Chromium-based browsers opened by name or by address can it be told where they have been")
            return
        for pid in self.screen.host_pids({c["pid"] for c in self.screen.windows()}).values():
            try:
                fd = os.pidfd_open(pid)
            except OSError:
                continue
            try:
                if screens.peer_ns(pid) == self.screen.meta["ns"]:  # still the one on this desk
                    signal.pidfd_send_signal(fd, signal.SIGINT)  # after SIGTERM it would leave without writing it down
                    ready(fd, 5.0)
            except OSError:
                pass
            finally:
                os.close(fd)
        try:
            with contextlib.closing(sqlite3.connect(f"file:{self.home}/browser/Default/History?mode=ro", uri=True, timeout=2)) as db:
                urls = [str(u) for (u,) in db.execute("SELECT url FROM urls")]
                gone = sum(n for (n,) in db.execute("SELECT seq FROM sqlite_sequence WHERE name = 'urls'")) - len(urls)
        except sqlite3.Error as exc:
            raise ValueError(f"not kept: the browser does not say where it has been ({exc})") from None
        # Windows without the browser's name, such as file dialogs, are of the same user, so their pages are in this history.
        others = [p.parent.name for p in (self.home / "browser").glob("*/Preferences") if p.parent.name != "Default"]
        if gone or others or self._tabs - {self._window}:
            raise ValueError("not kept: a second browser window was open, or its history was cleared, so it cannot be told where the browser has been")
        away = [u for u in urls if not routes.local(u)]
        if away or not urls:
            raise ValueError("not kept: in a browser, only jobs that stay on pages served by this machine (localhost) are remembered" + (f", and this one went to {routes.clean(re.sub(r'^[a-z]+://', '', away[0]).split('/')[0], 60)}" if away else ""))

    def close(self) -> None:
        self.cancel()
        with self.lock:
            self.wl.close()
            self.pulse.close()
            self.screen.close()


class _Known:
    """What earlier starts of an app taught: the titles of its splash screens, or that it has none."""

    def __init__(self, name: str):
        self.file = screens.STATE / "apps" / (re.sub(r"[^\w.-]", "_", name)[:60] + ".json") if name else None
        d = screens._read(self.file) if self.file else {}
        self.splash = [str(t) for t in d.get("splash", [])] if isinstance(d.get("splash"), list) else []
        self.plain = bool(d.get("plain"))

    def note(self, title: str | None) -> None:
        if not self.file or (title in self.splash if title else self.plain):
            return
        if title:
            self.splash = [*self.splash, title[:80]][-5:]
        self.plain = not self.splash
        try:
            self.file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.file.write_text(json.dumps({"splash": self.splash, "plain": self.plain}))
        except OSError:
            pass


def _blind(st: dict[str, Any]) -> int:
    """A step that goes to whatever has the keyboard (1) or to a fixed place (2), right or wrong."""
    where = next((st[k] for k in ("click", "move", "at", "drag", "scroll") if k in st), None)
    if where is not None:
        return 2 if isinstance(where, (list, tuple)) else 0
    return int(any(v in st for v in ("type", "key", "copy", "repeat")))


def _brief(st: dict[str, Any]) -> str:
    s = json.dumps(st, ensure_ascii=False)
    return s if len(s) < 90 else s[:87] + "..."


def browser_profiles_in_use() -> list[Path]:
    """
    Profile folders of browsers the user has open. A Chromium pointed at one of them, by whatever wrapper, would hand its
    page to that browser, so no app on a desk gets to see them.
    """
    out = []
    for p in Path("/proc").iterdir():
        try:
            if p.name.isdigit() and (args := (p / "cmdline").read_bytes()) and b"--user-data-dir=" in args:
                out += [Path(os.fsdecode(a[16:])) for a in args.split(b"\0") if a.startswith(b"--user-data-dir=/")]
        except OSError:
            pass
    ours = (screens.RT_ROOT, screens.STATE)
    return [d for d in dict.fromkeys(out) if not any(o in d.parents for o in ours)]


def resolve_command(app: str) -> str:
    """A command as it is, or the command behind an application's name ("Audacity", "org.gimp.GIMP")."""
    if not app:
        raise ValueError("`app` is empty")
    first = shlex.split(app)[0]
    if "=" in first or shutil.which(first) or Path(first).exists():
        return app
    want = app.lower()
    data = [os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share", *(os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":")]
    for df in (f for d in data for f in sorted(Path(d, "applications").glob("*.desktop"))):
        try:
            entry = df.read_text(errors="ignore").split("[Desktop Entry]", 1)[-1].split("\n[", 1)[0]
        except OSError:
            continue
        name, cmd = (re.search(rf"^{k}=(.+)$", entry, re.M) for k in ("Name", "Exec"))
        stem = df.stem.lower()
        if cmd and (want in (stem, name[1].strip().lower() if name else "") or stem.endswith("." + want)):
            return re.sub(r"\s*%[a-zA-Z]", "", cmd[1]).strip()
    return app
