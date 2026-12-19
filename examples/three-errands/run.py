#!/usr/bin/env python3
"""Three errands at once while the user keeps working.

Three agents (threads, each with its own MCP bridge process and its own private
nested Hyprland sandbox) run CONCURRENTLY through the Agent CUA MCP bridge:

  A. Audacity : generate a 2 s 440 Hz sine tone (Generate > Tone) and export it
                as WAV (File > Export Audio) into a folder.
  B. omacalc  : work out 3 subscriptions (12.99, 7.50, 21.00) with 8.25 % tax by
                pressing the calculator's real buttons.
  C. omawrite : write a title + three-line release note and save it as
                release-notes.md in a folder.

While they run, the user's real desktop is sampled every 100 ms (hyprctl
activewindow / monitors / clients) and the script asserts that no agent window
ever becomes the active window or shows up on a visible workspace.

Every errand is verified with ground truth that does not come from the tool:
a WAV file analysed with stdlib wave, a screenshot of the calculator display
read with tesseract, and the saved markdown file.

Usage:
  run.py [--sequential | --compare] [--keep] [--record out.mp4] [--workdir DIR]

stdlib only (needs hyprctl, grim, ffmpeg, tesseract on the host, and
audacity, omacalc, omawrite installed).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import wave
import array
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests"))
from e2e_benchmark import McpClient  # noqa: E402  (stdlib JSON-RPC stdio client for bin/omarchy-cua-mcp)

# ----------------------------------------------------------------------------
# The three goals exactly as handed to the agents (also first tried via cua_act)
# ----------------------------------------------------------------------------
GOAL_A = "generate a 2-second 440 Hz sine tone and export it as WAV to the given folder"
GOAL_B = "work out the monthly cost of 3 subscriptions at 12.99, 7.50 and 21.00 including 8.25% tax"
GOAL_C = "write a three-line release note with a title, then save it as release-notes.md in the given folder"

NOTE_LINES = ["# Release 2.4", "Fixed the export crash", "Faster startup", "Updated the docs"]
CALC_EXPECTED = (12.99 + 7.50 + 21.00) * 1.0825  # 44.912925

AGENT_CLASSES = {"omawrite", "omacalc", "audacity", "folio-chooser"}  # lower-case

T0 = time.perf_counter()
_print_lock = threading.Lock()


def say(tag: str, msg: str) -> None:
    with _print_lock:
        print(f"[{time.perf_counter() - T0:6.1f}s] {tag:<9} {msg}", flush=True)


# ----------------------------------------------------------------------------
# Small helpers around one agent = one MCP bridge + one sandbox
# ----------------------------------------------------------------------------
class Agent:
    def __init__(self, tag: str, sandbox: str, width: int, height: int, show_cursor: bool = True):
        self.tag, self.sb, self.w, self.h = tag, sandbox, width, height
        self.show_cursor = show_cursor
        self.c = McpClient()  # its own bridge process, like a separate agent
        self.meta: dict = {}
        self.session = f"agent-{tag.lower()}"
        self.act_attempts: list[dict] = []
        self.fallbacks: list[str] = []
        self.native_inputs = 0  # every native click / type_text / hotkey / press_key sent without cua_act
        self.t_start = time.perf_counter()
        self.last_pid = None

    def say(self, msg: str) -> None:
        say(self.tag, msg)

    # -- raw tool call, returns (structuredContent, is_error, text)
    def tool(self, _tool: str, **args):
        r = self.c.call(_tool, args)
        txt = " ".join(x.get("text", "") for x in r.get("content", []) if x.get("type") == "text")
        return (r.get("structuredContent") or {}), bool(r.get("isError")), txt

    def create(self) -> None:
        sc, err, txt = self.tool("cua_sandbox_create", name=self.sb, width=self.w, height=self.h,
                                 show_cursor=self.show_cursor)
        if err or "runtime_dir" not in sc:
            raise RuntimeError(f"sandbox create failed: {txt[:200]}")
        self.meta = sc
        self.say(f"sandbox {self.sb} up ({self.w}x{self.h})")
        # visible agent cursor with a glide, like the demo recordings
        self.tool("start_session", sandbox=self.sb, session=self.session)
        self.tool("set_agent_cursor_motion", sandbox=self.sb, session=self.session, style="signature_arc",
                  timing="fixed", glide_duration_ms=160, dwell_after_click_ms=40,
                  effects={"trail": "on", "glow": "on", "ripple": "on", "squish": "on"})

    def fix_portal_env(self, extra: dict[str, str]) -> None:
        """WORKAROUND (engine blocker): the sandbox's private D-Bus starts xdg-desktop-portal
        backends (the Folio file chooser) with the MAIN desktop's environment, so a sandboxed
        app's Save dialog opens on the user's real desktop and takes focus. Point the sandbox
        bus's activation environment at the sandbox before any portal is activated."""
        m = self.meta
        kv = {"XDG_RUNTIME_DIR": m["runtime_dir"], "WAYLAND_DISPLAY": m["wayland_display"],
              "HYPRLAND_INSTANCE_SIGNATURE": m["hypr_sig"], "DISPLAY": m.get("display") or ""}
        kv.update(extra)
        env = dict(os.environ, DBUS_SESSION_BUS_ADDRESS=m["dbus_address"])
        cmd = ["busctl", "--user", "call", "org.freedesktop.DBus", "/org/freedesktop/DBus",
               "org.freedesktop.DBus", "UpdateActivationEnvironment", "a{ss}", str(len(kv))]
        for k, v in kv.items():
            cmd += [k, v]
        r = subprocess.run(cmd, env=env, capture_output=True, text=True)
        self.fallbacks.append("portal-env workaround (busctl UpdateActivationEnvironment on the sandbox bus)")
        self.say(f"portal activation env pointed at the sandbox (rc={r.returncode})")

    def launch(self, command: str, wait_sec: float = 15, env: dict | None = None) -> dict:
        extra = {"env": env} if env else {}
        sc, err, txt = self.tool("cua_launch_app", app=command, sandbox=self.sb, wait_sec=wait_sec, **extra)
        if err or not sc.get("ok"):
            raise RuntimeError(f"launch failed: {txt[:200]}")
        self.last_pid = sc["pid"]
        return sc

    def windows(self, backend: str = "wayland") -> list[dict]:
        sc, _, _ = self.tool("list_windows", sandbox=self.sb, backend=backend)
        return sc.get("windows") or []

    def wait_window(self, pred, backend="wayland", timeout=15.0, interval=0.25):
        end = time.time() + timeout
        while time.time() < end:
            for w in self.windows(backend):
                if pred(w):
                    return w
            time.sleep(interval)
        return None

    def gone(self, win_id, backend="wayland", timeout=4.0) -> bool:
        end = time.time() + timeout
        while time.time() < end:
            if not any(w["window_id"] == win_id for w in self.windows(backend)):
                return True
            time.sleep(0.2)
        return False

    # -- native input; every call needs the window read first (screenshot context)
    def prime(self, win: dict, backend="wayland") -> None:
        self.tool("get_window_state", sandbox=self.sb, backend=backend, pid=win["pid"], window_id=win["window_id"],
                  include_accessibility_tree=False, include_screenshot=True, session=self.session)

    def click(self, win, x, y, backend="wayland"):
        self.native_inputs += 1
        self.prime(win, backend)
        sc, err, txt = self.tool("click", sandbox=self.sb, backend=backend, pid=win["pid"], window_id=win["window_id"],
                                 x=int(x), y=int(y), session=self.session)
        # x11 foreground delivery inside a sandbox sometimes reports "input was sent, but the prior focus
        # could not be restored"; the click did land, so that particular error is not fatal.
        if err and "input was sent" not in txt:
            raise RuntimeError(f"click({x},{y}) failed: {txt[:160]}")

    def type_text(self, win, text, backend="wayland"):
        self.native_inputs += 1
        sc, err, txt = self.tool("type_text", sandbox=self.sb, backend=backend, pid=win["pid"],
                                 window_id=win["window_id"], text=text, session=self.session)
        if err and "input was sent" not in txt:
            raise RuntimeError(f"type_text failed: {txt[:160]}")

    def hotkey(self, win, keys, backend="wayland"):
        self.native_inputs += 1
        sc, err, txt = self.tool("hotkey", sandbox=self.sb, backend=backend, pid=win["pid"],
                                 window_id=win["window_id"], keys=keys, session=self.session)
        if err and "input was sent" not in txt:
            raise RuntimeError(f"hotkey failed: {txt[:160]}")

    def press(self, win, key, backend="wayland"):
        self.native_inputs += 1
        sc, err, txt = self.tool("press_key", sandbox=self.sb, backend=backend, pid=win["pid"],
                                 window_id=win["window_id"], key=key, session=self.session)
        if err and "input was sent" not in txt:
            raise RuntimeError(f"press_key failed: {txt[:160]}")

    def window_size(self, win, backend="wayland") -> tuple[int, int]:
        sc, _, _ = self.tool("get_window_state", sandbox=self.sb, backend=backend, pid=win["pid"],
                             window_id=win["window_id"], include_accessibility_tree=False,
                             include_screenshot=True, session=self.session)
        b = sc.get("window_bounds") or win.get("bounds") or {}
        return int(b.get("width", self.w)), int(b.get("height", self.h))

    # -- the System-1 tool: try it with the real goal first and record honestly what it did
    def try_act(self, goal: str, win: dict, backend="wayland", label: str = "", **kw) -> dict:
        t = time.perf_counter()
        try:
            sc, err, txt = self.tool("cua_act", goal=goal, sandbox=self.sb, backend=backend, pid=win["pid"],
                                     window_id=win["window_id"], session=self.session, max_steps=6, **kw)
            rec = {"label": label or goal[:50], "status": sc.get("status") or ("error" if err else "?"),
                   "steps": sc.get("steps_executed"), "reason": (sc.get("reason") or txt or "")[:140],
                   "actions": [s.get("action_kind") for s in (sc.get("trace") or [])],
                   "seconds": round(time.perf_counter() - t, 1)}
        except Exception as e:  # a tool failure is a finding, not a crash
            rec = {"label": label or goal[:50], "status": "exception", "reason": str(e)[:140],
                   "seconds": round(time.perf_counter() - t, 1)}
        self.act_attempts.append(rec)
        self.say(f"cua_act [{rec['label']}] -> {rec['status']} ({rec['seconds']}s) {rec.get('reason', '')[:90]}")
        return rec

    def grim(self, out_png: Path) -> None:
        """Screenshot of THIS sandbox's headless output (never the user's monitors)."""
        m = self.meta
        env = dict(os.environ, XDG_RUNTIME_DIR=m["runtime_dir"], WAYLAND_DISPLAY=m["wayland_display"],
                   HYPRLAND_INSTANCE_SIGNATURE=m["hypr_sig"])
        subprocess.run(["grim", str(out_png)], env=env, check=True, capture_output=True, timeout=10)

    def env_for_recording(self) -> dict:
        m = self.meta
        return dict(os.environ, XDG_RUNTIME_DIR=m["runtime_dir"], WAYLAND_DISPLAY=m["wayland_display"],
                    HYPRLAND_INSTANCE_SIGNATURE=m["hypr_sig"])

    def destroy(self) -> None:
        try:
            self.tool("cua_sandbox_destroy", name=self.sb)
        except Exception as e:
            self.say(f"destroy error: {e}")
        self.c.close()


# ----------------------------------------------------------------------------
# Recorder: frames only from the nested HEADLESS output of one sandbox
# ----------------------------------------------------------------------------
class Rec:
    def __init__(self, env: dict, out: Path, fps: int = 15):
        self.env, self.out, self.fps = env, out, fps
        self._stop = threading.Event()
        self.ready = threading.Event()
        self.frames = 0

    def start(self):
        self.th = threading.Thread(target=self._run, daemon=True)
        self.th.start()
        self.ready.wait(10)

    def _run(self):
        p0 = subprocess.run(["grim", "-t", "ppm", "-"], env=self.env, capture_output=True, check=True)
        ff = subprocess.Popen(["ffmpeg", "-y", "-f", "image2pipe", "-vcodec", "ppm", "-r", str(self.fps), "-i", "-",
                               "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
                               str(self.out)], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL)
        self.ready.set()
        last, nxt, period = p0.stdout, time.perf_counter(), 1.0 / self.fps
        while not self._stop.is_set():
            try:
                p = subprocess.run(["grim", "-t", "ppm", "-"], env=self.env, capture_output=True, timeout=1.5)
                if p.returncode == 0 and p.stdout:
                    last = p.stdout
            except Exception:
                pass
            try:
                ff.stdin.write(last)
                self.frames += 1
            except BrokenPipeError:
                break
            nxt += period
            s = nxt - time.perf_counter()
            if s > 0:
                time.sleep(s)
        try:
            ff.stdin.close()
        except Exception:
            pass
        ff.wait(timeout=30)

    def stop(self):
        self._stop.set()
        self.th.join(timeout=40)


# ----------------------------------------------------------------------------
# Non-disruption sampler for the user's REAL desktop
# ----------------------------------------------------------------------------
def hj(*args):
    return json.loads(subprocess.check_output(["hyprctl", "-j", *args], text=True, timeout=3))


def hj_batch() -> tuple[dict, list, list]:
    """activewindow + monitors + clients in ONE hyprctl call (keeps the sampler near 100 ms)."""
    out = subprocess.check_output(["hyprctl", "--batch", "j/activewindow ; j/monitors ; j/clients"], text=True, timeout=3)
    dec, i, vals = json.JSONDecoder(), 0, []
    while i < len(out):
        while i < len(out) and out[i].isspace():
            i += 1
        if i >= len(out):
            break
        v, i = dec.raw_decode(out, i)
        vals.append(v)
    return vals[0], vals[1], vals[2]


class DesktopSampler(threading.Thread):
    """Every 100 ms: hyprctl activewindow / monitors / clients. A violation is an agent window
    (omawrite, omacalc, audacity, folio-chooser that was not there at the start) that is the active
    window or sits on a visible workspace. The user's own active-window changes are only counted."""

    def __init__(self, period=0.1):
        super().__init__(daemon=True)
        self.period, self._stop_ev = period, threading.Event()
        self.baseline = {c["address"] for c in hj("clients")}
        a = hj("activewindow")
        self.active_start = a.get("address")
        self.samples = 0
        self.errors = 0
        self.violations: list[dict] = []
        self.user_active_changes = 0
        self._last_active = self.active_start
        self.max_agent_windows_seen_hidden = 0

    def run(self):
        while not self._stop_ev.is_set():
            t = time.perf_counter()
            try:
                act, mons, clients = hj_batch()
                self.samples += 1
                visible = set()
                for m in mons:
                    visible.add(m["activeWorkspace"]["id"])
                    sp = m.get("specialWorkspace") or {}
                    if sp.get("id"):
                        visible.add(sp["id"])
                a_addr = act.get("address")
                if a_addr != self._last_active:
                    self.user_active_changes += 1
                    self._last_active = a_addr
                agent = [c for c in clients if c["address"] not in self.baseline
                         and (c.get("class") or "").lower() in AGENT_CLASSES]
                self.max_agent_windows_seen_hidden = max(self.max_agent_windows_seen_hidden, len(agent))
                for c in agent:
                    why = []
                    if c["address"] == a_addr:
                        why.append("active window")
                    if c["workspace"]["id"] in visible:
                        why.append(f"visible workspace {c['workspace']['id']}")
                    if why:
                        self.violations.append({"t": round(time.perf_counter() - T0, 2), "class": c["class"],
                                                "pid": c["pid"], "why": ", ".join(why)})
            except Exception:
                self.errors += 1
            s = self.period - (time.perf_counter() - t)
            if s > 0:
                self._stop_ev.wait(s)

    def stop(self):
        self._stop_ev.set()
        self.join(timeout=5)


# ----------------------------------------------------------------------------
# Errand A: Audacity (GDK_BACKEND=x11, see README: Wayland popup menus cannot be operated)
# ----------------------------------------------------------------------------
def errand_a(ag: Agent, work: Path, out_dir: Path) -> dict:
    home = work / "audacity"
    for d in ("home", "cfg", "data", "cache", "tmp"):
        (home / d).mkdir(parents=True, exist_ok=True)
    env = (f"env GDK_BACKEND=x11 GDK_SCALE=1 GDK_DPI_SCALE=1 TMPDIR={home}/tmp HOME={home}/home "
           f"XDG_CONFIG_HOME={home}/cfg XDG_DATA_HOME={home}/data XDG_CACHE_HOME={home}/cache audacity")
    ag.launch(env, wait_sec=20)
    X = "x11"

    def title_is(t):
        return lambda w: w.get("title") == t

    main = ag.wait_window(title_is("Audacity"), X, 25)
    if not main:
        raise RuntimeError("Audacity main window never appeared")
    ag.say("Audacity is up; first-run dialogs next")
    time.sleep(1.5)

    # First-run dialogs (incompatible plugins notice, welcome/survey): part of the job.
    tried_act = False
    for _ in range(10):
        dialogs = [w for w in ag.windows(X) if w["window_id"] != main["window_id"]]
        if not dialogs:
            break
        d = dialogs[-1]
        title = d.get("title")
        if title == "New Plugins":
            if not tried_act:
                tried_act = True
                ag.try_act("Click the Continue button", d, X, label="dialog Continue")
                if ag.gone(d["window_id"], X, 2.0):
                    continue
            ag.fallbacks.append("native click: New Plugins > Continue") if "New Plugins" not in " ".join(ag.fallbacks) else None
            ag.click(d, 570, 381, X)
        elif title == "Welcome to Audacity!":
            ag.click(d, 22, 618, X)      # "Don't show this again"
            time.sleep(0.6)
            ag.click(d, 766, 618, X)     # OK
        else:
            ag.say(f"unexpected dialog {title!r}; pressing Escape")
            ag.press(d, "Escape", X)
        time.sleep(1.2)
    ag.say("first-run dialogs dismissed")

    # Generate > Tone...
    ag.try_act("Open the Generate menu and choose Tone...", main, X, label="Generate > Tone")
    tone = ag.wait_window(title_is("Tone"), X, 1.0)
    for attempt in range(3):
        if tone:
            break
        try:
            ag.press(main, "Escape", X)  # close a menu the act attempt may have left open
        except RuntimeError:
            pass
        time.sleep(0.4)
        ag.click(main, 383, 13, X)       # Generate
        time.sleep(0.9)
        ag.click(main, 398, 258, X)      # Tone...
        tone = ag.wait_window(title_is("Tone"), X, 5)
    if not tone:
        raise RuntimeError("Tone dialog did not open")
    ag.fallbacks.append("native clicks: menu items (Audacity exposes no AT-SPI tree; OCR misses the menu)")
    ag.say("Tone dialog open (440 Hz Sine is the default); setting Duration to 2 s")
    ag.click(tone, 200, 190, X)          # tens-of-seconds digit of the Duration control
    time.sleep(0.3)
    ag.type_text(tone, "0", X)
    time.sleep(0.2)
    ag.type_text(tone, "2", X)
    time.sleep(0.4)
    ag.click(tone, 250, 229, X)          # Generate
    if not ag.gone(tone["window_id"], X, 8):
        raise RuntimeError("Tone dialog did not close")
    ag.say("tone generated")

    # File > Export Audio...
    exp = None
    for attempt in range(3):
        ag.click(main, 20, 13, X)        # File
        time.sleep(0.9)
        ag.click(main, 85, 151, X)       # Export Audio...
        exp = ag.wait_window(title_is("Export Audio"), X, 6)
        if exp:
            break
    if not exp:
        raise RuntimeError("Export Audio dialog did not open")
    ag.type_text(exp, "tone-440.wav", X)   # File Name field is focused and selected
    time.sleep(0.3)
    ag.click(exp, 279, 71, X)              # Folder field
    time.sleep(0.3)
    ag.hotkey(exp, ["ctrl", "a"], X)
    ag.type_text(exp, str(out_dir), X)
    time.sleep(0.4)
    ag.click(exp, 534, 481, X)             # Export
    target = out_dir / "tone-440.wav"
    end = time.time() + 12
    while time.time() < end and not (target.exists() and target.stat().st_size > 1000):
        time.sleep(0.2)
    time.sleep(0.5)
    ag.say(f"export done: {target.name} exists={target.exists()}")

    # ---- ground truth (stdlib wave + zero crossings)
    res = {"file": str(target)}
    if not target.exists():
        return {**res, "ok": False, "why": "no file"}
    with wave.open(str(target)) as w:
        n, sr, ch, sw = w.getnframes(), w.getframerate(), w.getnchannels(), w.getsampwidth()
        raw = w.readframes(n)
    if sw != 2:
        return {**res, "ok": False, "why": f"sample width {sw}"}
    s = array.array("h")
    s.frombytes(raw)
    mono = s[::ch]
    dur = n / sr
    cross = sum(1 for i in range(1, len(mono)) if (mono[i - 1] < 0) != (mono[i] < 0))
    freq = cross / 2 / dur
    peak = max(abs(x) for x in mono) / 32768
    ok = abs(dur - 2.0) < 0.1 and abs(freq - 440) < 5 and peak > 0.3
    res.update(ok=ok, duration_s=round(dur, 3), freq_hz=round(freq, 2), peak=round(peak, 2),
               sample_rate=sr, channels=ch)
    return res


# ----------------------------------------------------------------------------
# Errand B: omacalc
# ----------------------------------------------------------------------------
CALC_GRID = {"C": (0, 0), "7": (0, 1), "8": (1, 1), "9": (2, 1), "x": (3, 1), "4": (0, 2), "5": (1, 2),
             "6": (2, 2), "-": (3, 2), "1": (0, 3), "2": (1, 3), "3": (2, 3), "+": (3, 3), "0": (0, 4),
             ".": (1, 4), "<": (2, 4), "=": (3, 4)}
# Button centres as fractions of the window, measured from a screenshot of the 4x5 keypad.
CALC_X = [0.1354, 0.3787, 0.6221, 0.8646]
CALC_Y = [0.3886, 0.5195, 0.6490, 0.7799, 0.9108]


def read_display(png: Path, win_w: int, win_h: int, scratch: Path) -> tuple[str, float | None]:
    """Independent ground truth: crop the big result line out of a screenshot of the sandbox output
    and OCR it with tesseract (digits only)."""
    crop = scratch / "display.png"
    y0, y1 = int(win_h * 0.07), int(win_h * 0.25)
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(png), "-vf",
                    f"crop={win_w}:{y1 - y0}:1:{y0 + 1},negate,scale=iw*2:ih*2", str(crop)], check=True)
    out = subprocess.run(["tesseract", str(crop), "-", "--psm", "7", "-c",
                          "tessedit_char_whitelist=0123456789.-"], capture_output=True, text=True).stdout.strip()
    out = re.sub(r"\.{2,}", ".", out)   # tesseract sometimes doubles the decimal point
    try:
        return out, float(out)
    except ValueError:
        return out, None


def errand_b(ag: Agent, work: Path) -> dict:
    ag.launch("omacalc")
    win = ag.wait_window(lambda w: w.get("pid") == ag.last_pid, "wayland", 10)
    if not win:
        raise RuntimeError(f"omacalc window not found (pid {ag.last_pid}; windows: {ag.windows()})")
    time.sleep(0.8)
    bw, bh = ag.window_size(win)
    ag.say(f"calculator window {bw}x{bh}")
    # The real goal first: the System-1 tool, to see honestly what it does with this UI.
    act = ag.try_act("Press the calculator buttons to work out 12.99 + 7.50 + 21.00 and then multiply by 1.0825", win,
                     label="whole sum")

    def press(keys: str):
        for k in keys:
            cx, ry = CALC_GRID[k]
            ag.click(win, CALC_X[cx] * bw, CALC_Y[ry] * bh)

    # Native keypad clicks only when cua_act did not complete the sum itself; the result is read back either way.
    if act.get("status") == "completed":
        ag.say("cua_act reports completed: no native keypad input")
    else:
        ag.fallbacks.append("native pixel clicks on every keypad button (OCR does not read the keypad glyphs)")
        press("C")
        ag.say("pressing 12.99 + 7.50 + 21.00 =")
        press("12.99+7.50+21.00=")
        ag.say("pressing x 1.0825 =  (the 8.25% tax)")
        press("x1.0825=")
    time.sleep(1.0)
    shot = work / "calc_shot.png"
    ag.grim(shot)
    text, val = read_display(shot, bw, bh, work)
    ok = val is not None and abs(val - CALC_EXPECTED) < 0.0006
    ag.say(f"display reads {text!r}, expected {CALC_EXPECTED:.6f}")
    return {"ok": ok, "display": text, "expected": round(CALC_EXPECTED, 6)}


# ----------------------------------------------------------------------------
# Errand C: omawrite
# ----------------------------------------------------------------------------
def errand_c(ag: Agent, work: Path, out_dir: Path) -> dict:
    home = work / "omawrite"
    for d in ("home", "cfg", "data", "cache"):
        (home / d).mkdir(parents=True, exist_ok=True)
    # HOME and the XDG dirs all point into the throwaway work dir: the portal then serves the plain GTK file
    # chooser, whose sidebar shows nothing from the real machine (the Folio chooser would list the real home folders).
    # The engine now primes the sandbox bus's activation environment itself, so the portal file chooser opens
    # inside the sandbox (no busctl workaround). Per-launch env (cua_launch_app "env") replaces the `env ...` prefix.
    ag.launch("omawrite", env={"HOME": f"{home}/home", "XDG_CONFIG_HOME": f"{home}/cfg",
                               "XDG_DATA_HOME": f"{home}/data", "XDG_CACHE_HOME": f"{home}/cache"})
    win = ag.wait_window(lambda w: w.get("pid") == ag.last_pid and (w.get("title") or "").endswith("Write"),
                         "wayland", 10)
    if not win:
        raise RuntimeError("omawrite window not found")
    time.sleep(0.8)
    bw, bh = ag.window_size(win)
    act = ag.try_act("Type the three-line release note with a title and save it as release-notes.md", win,
                     label="whole note", text_inputs={"note": "\n".join(NOTE_LINES)})
    is_save = lambda w: w.get("title") == "Save File"  # noqa: E731
    dlg = ag.wait_window(is_save, "wayland", 2 if act.get("status") == "completed" else 0.1)
    if act.get("status") != "completed":
        if dlg:  # cua_act left a Save dialog open without finishing the note: close it, then do the whole thing natively
            ag.press(dlg, "Escape")
            ag.gone(dlg["window_id"], "wayland", 3)
        # cua_act did not finish the note: type it natively (replacing whatever it may have left), then open Save.
        ag.fallbacks.append("native click + type_text in the editor; keyboard in the portal save dialog")
        ag.click(win, bw * 0.5, bh * 0.42)            # focus the editor
        time.sleep(0.3)
        ag.hotkey(win, ["ctrl", "a"])                 # replace anything cua_act typed, never append a second copy
        ag.type_text(win, "\n".join(NOTE_LINES) + "\n")
        time.sleep(0.5)
        ag.click(win, 19, bh - 18)                    # the Save icon (bottom-left toolbar)
        dlg = ag.wait_window(is_save, "wayland", 12)
    if not dlg:
        raise RuntimeError("Save File dialog never appeared in the sandbox")
    ag.say("Save File dialog open (inside the sandbox)")
    time.sleep(0.8)
    res, _, _ = ag.tool("cua_file_dialog", sandbox=ag.sb, pid=ag.last_pid, path=str(out_dir / "release-notes.md"),
                        mode="save", wait_ms=5000)
    ag.say(f"cua_file_dialog: {res.get('status')} closed={res.get('dialog_closed')}")
    target = out_dir / "release-notes.md"
    end = time.time() + 10
    while time.time() < end and not target.exists():
        time.sleep(0.2)
    time.sleep(0.4)
    ag.say(f"saved: {target.name} exists={target.exists()}")
    if not target.exists():
        return {"ok": False, "why": "no file"}
    text = target.read_text()
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    ok = lines == NOTE_LINES
    return {"ok": ok, "lines": lines, "file": str(target)}


# ----------------------------------------------------------------------------
# Orchestration
# ----------------------------------------------------------------------------
def run_errand(kind: str, tag: str, args, work: Path, out_dir: Path, results: dict, agents: dict, ready: threading.Event | None):
    t0 = time.perf_counter()
    sizes = {"A": (1280, 720), "B": (560, 720), "C": (800, 720)}
    name = {"A": "aud", "B": "calc", "C": "write"}[kind]
    # Sandbox names are kept short for readability; the bridge hashes names that exceed its length limit.
    ag = Agent(kind, f"sce-{name}-{tag}", *sizes[kind])
    agents[kind] = ag
    try:
        ag.create()
        if ready is not None:
            ready.set()
        if kind == "A":
            res = errand_a(ag, work, out_dir)
        elif kind == "B":
            res = errand_b(ag, work)
        else:
            res = errand_c(ag, work, out_dir)
    except Exception as e:
        res = {"ok": False, "why": f"{type(e).__name__}: {e}"}
        ag.say(f"ERROR {res['why']}")
    res["seconds"] = round(time.perf_counter() - t0, 1)
    res["act_attempts"] = ag.act_attempts
    res["fallbacks"] = list(dict.fromkeys(ag.fallbacks))
    res["native_inputs"] = ag.native_inputs
    results[kind] = res
    ag.say(f"{'PASS' if res.get('ok') else 'FAIL'} in {res['seconds']}s")


def one_pass(args, mode: str, record: Path | None) -> dict:
    """mode: 'concurrent' or 'sequential'."""
    tag = f"{os.getpid() % 10000:04d}{int(time.time()) % 100:02d}"
    work = Path(tempfile.mkdtemp(prefix="errands-", dir=args.workdir))
    out_dir = work / "out"
    out_dir.mkdir()
    results: dict = {}
    agents: dict = {}
    sampler = DesktopSampler()
    sampler.start()
    t0 = time.perf_counter()
    recs: dict[str, Rec] = {}
    rec_files: dict[str, Path] = {}
    threads = []
    recorder_threads = []
    try:
        def go(kind):
            ready = threading.Event()
            th = threading.Thread(target=run_errand, args=(kind, tag, args, work, out_dir, results, agents, ready))
            th.start()
            threads.append(th)
            if record:
                def start_rec():
                    ready.wait(60)
                    ag = agents.get(kind)
                    if ag and ag.meta:
                        f = work / f"rec-{kind}.mp4"
                        rec_files[kind] = f
                        r = Rec(ag.env_for_recording(), f)
                        recs[kind] = r
                        r.start()
                rth = threading.Thread(target=start_rec, daemon=True)
                rth.start()
                recorder_threads.append(rth)
            return th

        if mode == "concurrent":
            for k in "ABC":
                go(k)
            for th in threads:
                th.join()
        else:
            for k in "ABC":
                th = go(k)
                th.join()
                if k in recs:
                    recs[k].stop()
    finally:
        wall = time.perf_counter() - t0
        for r in recs.values():
            try:
                r.stop()
            except Exception:
                pass
        sampler.stop()
        if not args.keep:
            for ag in agents.values():
                ag.destroy()
    if record and rec_files:
        compose(rec_files, record)
    out = {"mode": mode, "wall_s": round(wall, 1), "results": results,
           "sampler": {"samples": sampler.samples, "errors": sampler.errors,
                       "violations": sampler.violations, "user_active_changes": sampler.user_active_changes,
                       "max_agent_windows": sampler.max_agent_windows_seen_hidden}}
    if not args.keep:
        shutil.rmtree(work, ignore_errors=True)
    else:
        out["workdir"] = str(work)
    return out


def compose(files: dict[str, Path], out: Path) -> None:
    """Side by side: A | B | C with small captions, padded to the longest clip."""
    labels = {"A": "Audacity - 440 Hz tone to WAV", "B": "omacalc - 3 subscriptions plus 8.25 percent tax",
              "C": "omawrite - release note to .md"}
    ins, filt, names = [], [], []
    for i, k in enumerate("ABC"):
        if k not in files:
            continue
        ins += ["-i", str(files[k])]
        names.append(k)
    dur = max(float(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
                                             "csv=p=0", str(files[k])], text=True).strip() or 0) for k in names)
    parts = []
    for i, k in enumerate(names):
        cap = labels[k]
        parts.append(f"[{i}:v]tpad=stop_mode=clone:stop_duration={dur:.2f},scale=-2:600,pad=iw:ih+40:0:40:black,"
                     f"drawtext=text='{cap}':x=10:y=9:fontsize=21:fontcolor=white[v{i}]")
    stack = "".join(f"[v{i}]" for i in range(len(names))) + f"hstack=inputs={len(names)},scale=1920:-2[o]"
    fc = ";".join(parts + [stack])
    r = subprocess.run(["ffmpeg", "-y", "-v", "error", *ins, "-filter_complex", fc, "-map", "[o]", "-t", f"{dur:.2f}",
                        "-c:v", "libx264", "-crf", "20", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(out)],
                       capture_output=True, text=True)
    if r.returncode:
        print("compose failed:", r.stderr[:400])
    else:
        print(f"recorded {out}")


def report(p: dict) -> bool:
    print(f"\n=== {p['mode']} pass: wall {p['wall_s']}s ===")
    allok = True
    for k, title in (("A", "Audacity tone -> WAV"), ("B", "omacalc subscriptions"), ("C", "omawrite release note")):
        r = p["results"].get(k, {"ok": False, "why": "did not run"})
        allok &= bool(r.get("ok"))
        detail = {kk: vv for kk, vv in r.items() if kk not in ("act_attempts", "fallbacks", "ok", "seconds", "file")}
        print(f"  {k} {title:<24} {'PASS' if r.get('ok') else 'FAIL'}  {r.get('seconds', '?')}s  {detail}")
        for a in r.get("act_attempts", []):
            print(f"      cua_act [{a['label']}]: {a['status']} {a.get('actions') or ''} {a.get('reason', '')[:70]}")
        for f in r.get("fallbacks", []):
            print(f"      fallback: {f}")
    s = p["sampler"]
    nd_ok = not s["violations"] and s["samples"] > 0
    print(f"  non-disruption: {s['samples']} samples (every 100 ms), {len(s['violations'])} agent-window violations, "
          f"{s['errors']} sampler errors, mean interval {p['wall_s'] / max(1, s['samples']) * 1000:.0f} ms, "
          f"user's own active-window changes seen: {s['user_active_changes']}, "
          f"agent-class windows ever seen on the main compositor: {s['max_agent_windows']}")
    for v in s["violations"][:5]:
        print("      VIOLATION", v)
    return allok and nd_ok


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--sequential", action="store_true", help="run the three errands one after another")
    g.add_argument("--compare", action="store_true", help="run concurrent, then sequential, and print both times")
    ap.add_argument("--keep", action="store_true", help="leave the sandboxes and temp dir up")
    ap.add_argument("--record", metavar="OUT.mp4", help="record the three sandboxes side by side (concurrent pass)")
    ap.add_argument("--workdir", default=tempfile.gettempdir(), help="parent dir for the temp work dir")
    args = ap.parse_args()

    for tool in ("hyprctl", "grim", "ffmpeg", "tesseract", "audacity", "omacalc", "omawrite"):
        if not shutil.which(tool):
            print(f"missing requirement: {tool}")
            return 2

    ok = True
    passes = []
    if args.sequential:
        passes.append(one_pass(args, "sequential", None))
    else:
        passes.append(one_pass(args, "concurrent", Path(args.record) if args.record else None))
        if args.compare:
            passes.append(one_pass(args, "sequential", None))
    for p in passes:
        ok &= report(p)
    if args.compare and len(passes) == 2:
        seq_sum = sum(passes[1]["results"].get(k, {}).get("seconds", 0) for k in "ABC")
        print(f"\nconcurrent wall {passes[0]['wall_s']}s vs sequential wall {passes[1]['wall_s']}s "
              f"(sum of errand times {seq_sum:.1f}s)")
    print("\nRESULT:", "PASS" if ok else "FAIL")
    native = sum(r.get("native_inputs", 0) for r in passes[0]["results"].values())
    print("EXAMPLE_RESULT " + json.dumps({"pass": bool(ok), "seconds": passes[0]["wall_s"],
          "native_fallback_steps": native}), flush=True)
    print("JSON:", json.dumps([{k: v for k, v in p.items()} for p in passes])[:100000])
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
