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

import io
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from . import screens, sight
from .config import sanitize_slug
from .wl import BTN, MODS, Frame, WaylandDesk, WaylandError, parse_key

_BROWSER = re.compile(r"(chrom(e|ium)|brave|vivaldi|msedge|microsoft-edge)", re.I)
# Where browsers keep their profile. Opening the real one would hand the page to the browser on the user's screen.
_PROFILES = (".config/google-chrome", ".config/google-chrome-beta", ".config/chromium", ".config/BraveSoftware", ".config/vivaldi", ".config/microsoft-edge", ".config/opera", ".mozilla", ".config/mozilla", ".zen", ".librewolf")
MAX_WAIT = 300.0
NEAR = 250  # pixels: how far from `near` a label may be
# Compiled shaders and font indexes: no user data, and rebuilding them made Blender show an empty window for ten seconds
# on every start. Linked into each clean home; everything else in it is thrown away.
_WARM = ("nvidia", "mesa_shader_cache", "fontconfig", "blender/vk-spirv-cache", "blender/vk-pipeline-cache", "blender/gl-shader-cache")
VERBS = ("click", "type", "key", "copy", "scroll", "drag", "move", "wait", "wait_gone", "wait_file", "focus")
_COMMON = {"timeout"}
_ARGS = {
    "click": {"button", "count", "mods", "near", "nth"},
    "type": {"at", "clear", "enter", "near", "nth"},
    "key": {"times"},
    "copy": {"keys"},
    "scroll": {"dy", "dx"},
    "drag": {"button", "mods"},
    "move": {"near", "nth"},
    "wait": set(), "wait_gone": set(), "wait_file": set(), "focus": set(),
}


class StepError(RuntimeError):
    pass


class Cancelled(StepError):
    pass


class _Died(RuntimeError):
    pass


def check_steps(steps: Any) -> list[dict[str, Any]]:
    """Validate the whole batch before anything runs, so a typo in step 5 cannot leave steps 1-4 half done."""
    if not isinstance(steps, list) or not steps:
        raise ValueError("`steps` must be a non-empty list")
    if len(steps) > 60:
        raise ValueError("at most 60 steps per call")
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
        for k, lo, hi in (("timeout", 0, MAX_WAIT), ("count", 1, 3), ("times", 1, 100), ("nth", 1, 999)):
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
    raise ValueError(f"step {i}: target must be [x, y]" + (" or the visible text" if text else ""))


class Desk:
    restless = False  # something small, such as a spinner, was still moving when the last step settled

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
        self.last: Frame | None = None
        self._prev: Frame | None = None  # the screen before this batch's previous step: tells a new label from an old one
        self._n = 0
        self._bg: Any = None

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
            prefs.write_text(json.dumps({"credentials_enable_service": False, "profile": {"password_manager_enabled": False}, "browser": {"has_seen_welcome_page": True}}))
        rest = [a for a in argv[1:] if not a.startswith("--user-data-dir")]
        if self.profile == "clean":
            rest.insert(0, "--disable-extensions")  # system-wide ones would open their own tabs
        return [argv[0], f"--user-data-dir={prof}", "--no-first-run", "--no-default-browser-check", "--password-store=basic", "--ozone-platform=wayland", "--disable-features=Translate", *rest]

    def launch(self, app: str, *, env: dict[str, str] | None = None, cwd: str | None = None, timeout: float = 20.0) -> dict[str, Any]:
        with self.lock:
            app = app.strip()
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
            if browser:
                argv = self._browser_cmd(argv)
            for k in env or {}:
                if not re.match(r"^[A-Za-z_]\w{0,63}$", k):
                    raise ValueError(f"invalid environment variable name {k!r}")
            try:
                return self._start([*pre, *argv], env, cwd, timeout)
            except _Died:
                if not browser:
                    raise
                # A browser that dies at startup has almost always lost the GPU (no free video memory): draw on the CPU.
                return self._start([*pre, argv[0], "--disable-gpu", *argv[1:]], env, cwd, timeout)

    def _start(self, argv: list[str], env: dict[str, str] | None, cwd: str | None, timeout: float) -> dict[str, Any]:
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
            while time.monotonic() - t0 < timeout:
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
                how = f"exited with code {exited.read_text().strip()} before opening a window" if gone else f"opened no window within {timeout:.0f}s"
                raise (_Died if gone else RuntimeError)(f"{Path(argv[0]).name} {how}." + (f" Its output:\n{tail}" if tail.strip() else ""))
            appeared = time.monotonic() - t0
            self._ready(before, t0 + max(timeout, appeared + 15.0))
            new = next((c for c in self.screen.windows() if c["id"] not in before), new)
            return {"window": new["title"] or new["app"], "appeared_s": round(appeared, 2), "ready_s": round(time.monotonic() - t0, 2), "blank": self._empty_window([c for c in self.screen.windows() if c["id"] == new["id"]])}

    def _ready(self, before: set[str], end: float) -> None:
        """Past the splash screen: a window is up, the picture holds still and the app has stopped loading."""
        calm = 0
        # An app that waits for the disk or the GPU is still and idle too, but has drawn nothing yet.
        blank_until = min(end, time.monotonic() + 8.0)
        while time.monotonic() < end:
            _, moving = self.settle(None, react=0.18, quiet=0.15, cap=2.0)
            mine = [c for c in self.screen.windows() if c["id"] not in before]
            splash = all(re.search(r"splash|starting up|loading", str(c.get("title")), re.I) for c in mine)
            blank = time.monotonic() < blank_until and self._empty_window(mine)
            calm = 0 if (moving or splash or blank or self.busy()) else calm + 1
            if calm >= 2:
                return

    def busy(self) -> bool:
        """
        True while an app on this desk has a thread that wants most of a CPU core, i.e. is still working on something.
        Waiting for a free core counts: on an overloaded machine a loading app gets only a small share.
        """
        def demand() -> dict[int, tuple[int, int]]:
            out: dict[int, tuple[int, int]] = {}
            todo = list(self.screen.host_pids({c["pid"] for c in self.screen.windows()}).values())
            while todo:  # and whatever they started: a browser does its work in children
                try:
                    for t in Path(f"/proc/{todo.pop()}/task").iterdir():
                        ran, waited, _ = (t / "schedstat").read_text().split()
                        out[int(t.name)] = int(ran), int(waited)
                        todo += (t / "children").read_text().split()
                except (OSError, ValueError):
                    pass
            return out

        a, t0 = demand(), time.monotonic_ns()
        self._sleep(0.1)
        b, dt = demand(), time.monotonic_ns() - t0
        for t in b.keys() & a.keys():
            ran, waited = (y - x for x, y in zip(a[t], b[t]))
            if ran + waited > 0.6 * dt and ran > 0.06 * dt:
                return True
        return False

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
    def settle(self, before: Frame | None, *, react: float = 0.25, quiet: float = 0.09, cap: float = 1.5) -> tuple[Frame, bool]:
        """Watch the screen until it reacts and then holds still. Returns (frame, still_moving)."""
        t0 = time.monotonic()
        prev = before or self.wl.capture()
        parr = prev.array()
        reacted, last_move, last_any = False, t0, 0.0
        same = 0  # looks in a row without a change that counts: on a stalled machine, time alone says nothing
        hot: dict[tuple[int, int], int] = {}
        while True:
            self._sleep(0.012)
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
                # Tiles that never stop (spinner, video, blinking caret) must not hold the step up forever. A few
                # tiles are only waited for while they are new, which a progress bar's are and a caret's are not.
                often = 4 if n <= 3 and reacted else 12
                if (now - t0 < 0.5 and often == 12) or any(hot[k] < often for k in keys):
                    last_move, same = now, 0
                reacted = True
            prev, parr = f, arr
            if same >= 3 and now - (last_move if reacted else t0) >= (quiet if reacted else react):
                break
            if now - t0 >= cap:
                self.last, self.restless = f, True
                return f, True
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
        im = (frame or self.last or self.wl.capture()).image()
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
        if not isinstance(target, str):
            x, y = float(target[0]), float(target[1])
            w, h = self.wl.size
            if not (0 <= x < w and 0 <= y < h):
                raise StepError(f"[{x:.0f},{y:.0f}] is outside the {w}x{h} screen")
            return x, y, ""
        start = time.monotonic()
        end = start + timeout
        st = {**step, "_t": target}
        amb: StepError | None = None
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
            hopeless = "timeout" not in step and now - still_since > 1.5 and not self.busy()
            if now >= end or hopeless:
                raise amb or StepError(f"\"{target}\" is not visible on screen (waited {now - start:.1f}s){self._suggest(hits)}")
            if self._until_change(min(0.25, max(0.05, end - now))):
                still_since = time.monotonic()

    def _until_change(self, limit: float) -> bool:
        a = self.last.array() if self.last else None
        end = time.monotonic() + limit
        while time.monotonic() < end:
            self._sleep(0.03)
            f = self.wl.capture()
            if a is None or int(sight.changed_tiles(a, f.array()).sum()) > 0:
                return True
        return False

    # -- doing --------------------------------------------------------------------------------------------------
    def do(self, steps: list[dict[str, Any]]) -> dict[str, Any]:
        check_steps(steps)
        with self.lock:
            t0 = time.monotonic()
            self._online()
            wins = self.screen.windows()
            start = self.look()
            self._prev = None
            notes: list[str] = []
            done, error, moving = 0, None, False
            for i, st in enumerate(steps, 1):
                try:
                    note, moving = self._one(st, last=i == len(steps))
                    if note:
                        notes.append(f"{i}. {note}")
                    done = i
                except WaylandError as exc:
                    # Whether the step got through is unknown, so it is reported and not repeated.
                    error = f"Step {i} of {len(steps)} ({_brief(st)}) was cut off: {exc}. Check the screen before repeating it."
                    try:
                        self.look()
                    except (WaylandError, OSError):
                        error += " The desk is not answering right now; try desk_see in a few seconds."
                    break
                except StepError as exc:
                    error = f"Stopped at step {i} of {len(steps)} ({_brief(st)}): {exc}"
                    break
            working = False
            if not error:
                self.last, moving = self.settle(self.last, react=0.45, quiet=0.12, cap=2.0)
                # A still picture is not proof: the app may be computing before it redraws.
                for _ in range(4):
                    working = self.busy()
                    if not working:
                        break
                    self.last, moving = self.settle(self.last, react=0.5, quiet=0.12, cap=1.5)
            after = self.screen.windows()
            a0, a1 = {c["id"]: c for c in wins}, {c["id"]: c for c in after}
            box = sight.tiles_bbox(sight.changed_tiles(start.array(), self.last.array()), self.last.w, self.last.h)
            res = {
                "ok": error is None,
                "done": done,
                "total": len(steps),
                "error": error,
                "notes": notes,
                "seconds": round(time.monotonic() - t0, 2),
                "changed": list(box) if box else None,
                "still_moving": moving or self.restless,
                "working": working,
                "opened": [c["title"] or c["app"] for a, c in a1.items() if a not in a0],
                "closed": [c["title"] or c["app"] for a, c in a0.items() if a not in a1],
            }
            self.read_ahead()
            return res

    def _one(self, st: dict[str, Any], *, last: bool) -> tuple[str, bool]:
        verb = next(v for v in VERBS if v in st)
        was = self.last
        try:
            return self._act(verb, st[verb], st, last)
        finally:
            self._prev = was

    def _act(self, verb: str, val: Any, st: dict[str, Any], last: bool) -> tuple[str, bool]:
        timeout = float(st.get("timeout", 5.0))
        before = self.last
        note = ""
        if verb in ("click", "move"):
            x, y, note = self.locate(val, st, timeout)
            before = self.last
            if verb == "click":
                self.wl.click(x, y, button=st.get("button", "left"), count=int(st.get("count", 1)), mods=tuple(st.get("mods") or ()))
            else:
                self.wl.move(x, y)
            note = f"{verb} {json.dumps(val, ensure_ascii=False)} {note}" if note else ""
        elif verb == "type":
            if "at" in st:
                x, y, note = self.locate(st["at"], st, timeout)
                self.wl.click(x, y)
                self.settle(self.last, react=0.12, quiet=0.05, cap=0.6)
                note = f"typed at {json.dumps(st['at'], ensure_ascii=False)} {note}" if note else ""
            if st.get("clear"):
                self.wl.key("ctrl+a")
                time.sleep(0.03)
                self.wl.key("BackSpace")
            self.wl.type(val)
            if st.get("enter"):
                time.sleep(0.03)
                self.wl.key("Return")
            before = self.last
        elif verb == "key":
            for _ in range(int(st.get("times", 1))):
                self.wl.key(val)
        elif verb == "copy":
            return self._copy(val, str(st.get("keys", "ctrl+c")), float(st.get("timeout", 1.5))), False
        elif verb == "scroll":
            x, y, _ = self.locate(val, st, 0)
            self.wl.scroll(x, y, dy=int(st.get("dy", 0)), dx=int(st.get("dx", 0)))
        elif verb == "drag":
            pts = [self.locate(p, st, 0)[:2] for p in val]
            self.wl.drag(pts, button=st.get("button", "left"), mods=tuple(st.get("mods") or ()))
        elif verb == "wait":
            if isinstance(val, (int, float)):
                return self._pause(val / 1000), False
            return self._wait_text(val, float(st.get("timeout", 15.0))), False
        elif verb == "wait_gone":
            end = time.monotonic() + float(st.get("timeout", 15.0))
            while self._titled(val, whole=True) or any(h["score"] >= 0.88 or h["sure"] for h in self._hits(val)):
                if time.monotonic() >= end:
                    raise StepError(f"\"{val}\" is still on screen")
                self._until_change(0.5)
            return "", False
        elif verb == "wait_file":
            return self._wait_file(val, float(st.get("timeout", 15.0))), False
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
        if last:
            return note, False  # the caller does the final, longer settle
        quick = verb in ("type", "key", "move")
        if verb in ("click", "key", "type"):
            self._fit()
        _, moving = self.settle(before, react=0.10 if quick else 0.25, quiet=0.05 if quick else 0.08, cap=0.8 if quick else 1.5)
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

    def _wait_text(self, text: str, timeout: float) -> str:
        """Only looks, so any line or window title that contains the text counts."""
        end = time.monotonic() + timeout
        while True:
            w = self._titled(text)
            if w:
                self.look()
            if w and not self._empty_window([w]):
                self.settle(self.last, react=0.2, quiet=0.1, cap=1.5)
                return f"window \"{w['title']}\" is open"
            hits = [h for h in self._hits(text) if h["score"] >= 0.88 or h["sure"]]
            if hits:
                return f"\"{text}\" visible @[{hits[0]['x']},{hits[0]['y']}]"
            left = end - time.monotonic()
            if left <= 0:
                raise StepError(f"\"{text}\" did not appear within {timeout:g}s{self._suggest(self._hits(text)).replace('Not clicked, but similar', 'Similar')}")
            self._until_change(min(0.25, left))

    def _pause(self, sec: float) -> str:
        """
        Wait, but not past the point where the picture is still and the app has nothing left to do. A long wait is for
        something slow, and work on the GPU or a server looks idle from here: it ends early only after a change.
        """
        t0 = time.monotonic()
        start = self.last
        need = 0.0 if sec <= 2 else 2.0
        calm = t0
        while (left := t0 + sec - time.monotonic()) > 0:
            f = self.last
            _, mv = self.settle(f, react=min(0.45, left), quiet=0.1, cap=max(0.05, min(2.0, left)))
            moved = f is None or bool((sight.changed_tiles(f.array(), self.last.array())).any())
            now = time.monotonic()
            if mv or self.busy():
                calm = now
            elif moved and need:
                calm = now
            elif now - calm >= need and not (sec > 4 and start and not sight.changed_tiles(start.array(), self.last.array()).any()) and not self._empty_window():
                return f"wait ended after {now - t0:.1f}s: screen still and app idle" if need else ""
        return ""

    def _fit(self) -> None:
        if self.screen.kind == "hyprland":
            self.screen.windows()

    def _wait_file(self, path: str, timeout: float) -> str:
        p = Path(path).expanduser()
        end, prev = time.monotonic() + timeout, None
        while time.monotonic() < end:
            try:
                s = p.stat()
                cur = (s.st_size, s.st_mtime_ns)
                if s.st_size and cur == prev:
                    return f"{p} ready, {s.st_size} bytes"
                prev = cur
            except OSError:
                prev = None
            self._sleep(0.25)
        raise StepError(f"{p} was not written within {timeout:.0f}s")

    def close(self) -> None:
        self.cancel()
        with self.lock:
            self.wl.close()
            self.screen.close()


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
