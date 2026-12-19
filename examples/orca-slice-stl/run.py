#!/usr/bin/env python3
"""Slice an STL in the real OrcaSlicer GUI, driven only through the Agent CUA MCP bridge.

Task given to the agent: "import this STL, pick a generic printer and the 0.2 mm
standard quality profile, slice it, and export the G-code to the given folder".

Everything happens inside a private nested Hyprland sandbox (Tier 2), with a
throw-away HOME / XDG dirs / OrcaSlicer data dir, so the user's printers,
profiles and cloud login are never touched and nothing is ever sent to a printer.

Usage:  run.py [--keep] [--record out.mp4] [--name sandbox-name]
Env:    ORCA_BIN   path to the OrcaSlicer binary or AppRun (default: derived from
                   the `orca-slicer` launcher found on PATH)
Exit 0 only if the exported G-code passes the ground-truth checks.
"""
from __future__ import annotations

import argparse
import os
import json
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests"))
from e2e_benchmark import McpClient  # noqa: E402  (stdlib-only JSON-RPC stdio client)

SESSION = "orca"
T0 = time.perf_counter()
TIMINGS: list[tuple[str, float]] = []

# Fixed 1700x1400 sandbox: OrcaSlicer's first-run wizard window is 1640x1320 and would
# not fit in a 1280x720 output. Pixel positions below are for this size (fallback clicks only).
SB_W, SB_H = 1700, 1400
FALLBACK_XY = {
    "ssl_yes": (1315, 796),          # first-run "use system SSL certificate?" dialog, Yes
    "update_cancel": (1388, 1214),   # "New version of Orca Slicer" dialog, Cancel
    "slice_plate": (1100, 110),      # green "Slice plate" button, top right of the Prepare tab
    "process_combo": (430, 717),     # Process preset drop-down in the Prepare sidebar
    "process_0_20_standard": (322, 1013),  # "0.20mm Standard @MyMarlin" in the popup list
}


def log(msg: str) -> None:
    print(f"[{time.perf_counter() - T0:6.1f}s] {msg}", flush=True)


def stl_cube(path: Path, size: float = 20.0) -> None:
    """Binary STL of a size mm calibration cube, stdlib only."""
    v = [(x * size, y * size, z * size) for z in (0, 1) for y in (0, 1) for x in (0, 1)]
    quads = [(0, 2, 3, 1), (4, 5, 7, 6), (0, 1, 5, 4), (2, 6, 7, 3), (0, 4, 6, 2), (1, 3, 7, 5)]
    tris = []
    for a, b, c, d in quads:
        tris += [(a, b, c), (a, c, d)]
    with open(path, "wb") as f:
        f.write(b"calibration cube".ljust(80, b"\0"))
        f.write(struct.pack("<I", len(tris)))
        for t in tris:
            f.write(struct.pack("<12fH", 0, 0, 0, *[c for i in t for c in v[i]], 0))


def find_orca() -> str:
    env = os.environ.get("ORCA_BIN")
    if env:
        return env
    launcher = shutil.which("orca-slicer")
    if not launcher:
        sys.exit("set ORCA_BIN to the OrcaSlicer binary/AppRun (no `orca-slicer` on PATH)")
    try:
        txt = Path(launcher).read_text()
        m = re.search(r"^\s*exec\s+(\S+)", txt, re.M)
        if m and os.access(m.group(1), os.X_OK):
            return m.group(1)  # the real binary: avoids the launcher's own --datadir
    except (UnicodeDecodeError, OSError):
        pass
    return launcher


class Recorder:
    """grim -> ffmpeg capture of the nested HEADLESS output only (never a real monitor)."""

    def __init__(self, env: dict, out: Path, fps: int = 15):
        self.env, self.out, self.fps = env, out, fps
        self.stop_ev = threading.Event()
        self.ready = threading.Event()

    def start(self) -> None:
        self.th = threading.Thread(target=self._run, daemon=True)
        self.th.start()
        self.ready.wait(15)

    def _grab(self, timeout: float = 2.0):
        r = subprocess.run(["grim", "-t", "ppm", "-"], env=self.env, capture_output=True, timeout=timeout)
        return r.stdout if r.returncode == 0 and r.stdout else None

    def _run(self) -> None:
        last = self._grab(10)
        ff = subprocess.Popen(
            ["ffmpeg", "-y", "-f", "image2pipe", "-vcodec", "ppm", "-r", str(self.fps), "-i", "-",
             "-vf", "scale=1280:-2:flags=lanczos", "-c:v", "libx264", "-preset", "veryfast",
             "-crf", "18", "-pix_fmt", "yuv420p", str(self.out)],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        t0 = time.perf_counter()
        written = 0
        self.ready.set()
        while not self.stop_ev.is_set():
            try:
                g = self._grab()
                last = g or last
            except Exception:
                pass
            due = int((time.perf_counter() - t0) * self.fps) + 1  # real-time pacing
            try:
                while written < due:
                    ff.stdin.write(last)
                    written += 1
            except BrokenPipeError:
                break
        try:
            ff.stdin.close()
        except Exception:
            pass
        ff.wait(timeout=60)

    def stop(self) -> None:
        self.stop_ev.set()
        self.th.join(timeout=60)


class Agent:
    """Thin wrapper over the MCP bridge: one sandbox, one OrcaSlicer pid."""

    def __init__(self, cli: McpClient, sb: str):
        self.c, self.sb, self.pid = cli, sb, None
        self.acts: list[dict] = []
        self.fallbacks: list[str] = []
        self.native_inputs = 0  # actual native input calls (click, press_key, hotkey, type_text)

    def call(self, name: str, args: dict | None = None) -> dict:
        r = self.c.call(name, args or {})
        return r.get("structuredContent") or {}

    def windows(self) -> list[dict]:
        return self.call("list_windows", {"sandbox": self.sb, "backend": "x11"}).get("windows", [])

    def win(self, sub: str) -> dict | None:
        for w in self.windows():
            if sub in w.get("title", ""):
                return w
        return None

    def wait_win(self, sub: str, timeout: float = 20.0) -> dict | None:
        end = time.time() + timeout
        while time.time() < end:
            w = self.win(sub)
            if w:
                return w
            time.sleep(0.4)
        return None

    def wait_gone(self, sub: str, timeout: float = 20.0) -> bool:
        end = time.time() + timeout
        while time.time() < end:
            if not self.win(sub):
                return True
            time.sleep(0.4)
        return False

    def target(self, w: dict) -> dict:
        return {"sandbox": self.sb, "backend": "x11", "pid": w["pid"], "window_id": w["window_id"],
                "session": SESSION}

    def act(self, sub: str, goal: str, max_steps: int = 5) -> dict | None:
        """cua_act on the window whose title contains `sub`. Returns the result, or None if the
        window is gone / the call errored (these are retried or fallen back from by the caller)."""
        w = self.win(sub)
        if not w:
            return None
        t = time.perf_counter()
        try:
            r = self.call("cua_act", {**self.target(w), "goal": goal, "max_steps": max_steps})
        except RuntimeError as e:
            r = {"status": "rpc_error", "reason": str(e)}
        if "status" not in r:
            r = {"status": "error", "reason": str(r.get("error") or r)[:200]}
        labels = [s.get("target_label") for s in r.get("trace", []) if s.get("target_label")]
        log(f"cua_act {goal!r} -> {r.get('status')} labels={labels} "
            f"({time.perf_counter() - t:.1f}s) {('| ' + str(r.get('reason'))[:110]) if r.get('status') != 'completed' else ''}")
        self.acts.append({"goal": goal, "status": r.get("status")})
        return r

    def click(self, sub: str, xy: tuple[int, int]) -> None:
        """Native click at sandbox-screen pixel xy, delivered via the window that owns pid."""
        w = self.win(sub) or self.win("OrcaSlicer") or (self.windows() or [None])[0]
        if not w:
            return
        self.fallbacks.append(f"click{xy}")
        self.native_inputs += 1
        self.call("click", {**self.target(w), "x": xy[0], "y": xy[1], "coordinate_frame": "desktop"})

    def key(self, sub: str, key: str) -> None:
        w = self.win(sub)
        if w:
            self.native_inputs += 1
            self.call("press_key", {**self.target(w), "key": key})

    def hotkey(self, sub: str, keys: list[str]) -> None:
        w = self.win(sub)
        if w:
            self.native_inputs += 1
            self.call("hotkey", {**self.target(w), "keys": keys})

    def type(self, sub: str, text: str) -> None:
        w = self.win(sub)
        if w:
            self.native_inputs += 1
            self.call("type_text", {**self.target(w), "text": text})


def step(name: str):
    class _S:
        def __enter__(self):
            self.t = time.perf_counter()
            log(f"STEP {name}")

        def __exit__(self, et, ev, tb):
            dt = time.perf_counter() - self.t
            TIMINGS.append((name, dt))
            log(f"  done {name} in {dt:.1f}s" if et is None else f"  FAILED {name}: {ev}")
    return _S()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--keep", action="store_true", help="leave sandbox and temp dir in place")
    ap.add_argument("--record", metavar="MP4", help="record the sandbox output while running")
    ap.add_argument("--name", default="sc-orca-slice", help="sandbox name (unique per agent)")
    args = ap.parse_args()

    orca = find_orca()
    probe = subprocess.run(["unshare", "-rn", "sh", "-c", "tail -n +3 /proc/net/dev | cut -d: -f1 | tr -d ' '"], capture_output=True, text=True)
    if probe.returncode != 0 or probe.stdout.split() not in ([], ["lo"]):
        print("skipped: needs `unshare -rn` (an unprivileged network namespace) so OrcaSlicer runs without network access")
        return 2
    base = Path(tempfile.mkdtemp(prefix="orca-slice-"))
    home, work, out = base / "home", base / "work", base / "out"
    for d in (home / "config", home / "data", home / "cache", home / "orca-data", work, out):
        d.mkdir(parents=True)
    stl = work / "calibration_cube_20mm.stl"
    stl_cube(stl)
    launcher = base / "launch-orca.sh"
    launcher.write_text(
        "#!/bin/sh\n"
        f"export HOME='{home}' XDG_CONFIG_HOME='{home}/config' XDG_DATA_HOME='{home}/data' "
        f"XDG_CACHE_HOME='{home}/cache' GDK_BACKEND=x11\n"
        f"cd '{work}'\n"  # file dialogs open here, not in the real home
        # No network at all for the app: a private network namespace with only a (down) loopback, so the update
        # check, the SSL/online services and the cloud plug-in cannot reach anything. Unix sockets (Wayland, D-Bus,
        # X11) are filesystem paths and keep working.
        f"exec unshare -rn '{orca}' --datadir '{home}/orca-data'\n")
    launcher.chmod(0o755)
    gcode = out / "calibration_cube_0.2mm.gcode"

    cli = McpClient()
    ag = Agent(cli, args.name)
    rec = None
    ok = False
    try:
        with step("create sandbox (1700x1400, agent cursor on)"):
            sbm = ag.call("cua_sandbox_create", {"name": args.name, "width": SB_W, "height": SB_H, "show_cursor": True})
            ag.call("start_session", {"sandbox": args.name, "session": SESSION})
            ag.call("set_agent_cursor_motion", {
                "sandbox": args.name, "session": SESSION, "style": "signature_arc", "timing": "fixed",
                "glide_duration_ms": 140, "dwell_after_click_ms": 40,
                "effects": {"trail": "on", "glow": "on", "ripple": "on", "squish": "on"}})
        if args.record:
            env = dict(os.environ, XDG_RUNTIME_DIR=sbm["runtime_dir"], WAYLAND_DISPLAY=sbm["wayland_display"],
                       HYPRLAND_INSTANCE_SIGNATURE=sbm["hypr_sig"])
            rec = Recorder(env, Path(args.record))
            rec.start()
            log(f"recording sandbox output to {args.record}")

        with step("launch OrcaSlicer (clean HOME and data dir)"):
            l = ag.call("cua_launch_app", {"app": str(launcher), "sandbox": args.name, "backend": "x11",
                                           "session": SESSION})
            assert l.get("ok"), l
            ag.pid = l["pid"]

        with step("first-run: accept system SSL certificate prompt"):
            # cua_act cannot find the label on this dialog (it escalates); keep the attempt, then fall back.
            ag.act("OrcaSlicer", 'Click "Yes"', 2)
            for _ in range(4):
                ssl = [w for w in ag.windows() if w.get("title") == "OrcaSlicer"]  # the prompt's exact title
                if not ssl:
                    break  # prompt gone: splash / wizard are loading
                ag.click("OrcaSlicer", FALLBACK_XY["ssl_yes"])  # first click after launch is often ignored
                time.sleep(2.0)
            assert ag.wait_win("Setup Wizard", 30), "setup wizard never appeared"
            time.sleep(1.5)

        with step("setup wizard (region, printer, filament, stealth mode, plugins)"):
            wiz = [
                ('Click the "Get Started" button', 3),
                ('Select "North America" in the region list, then click "Next"', 5),
                ('Click the "Marlin" printer tile, then click "Next"', 5),
                ('Click "Next"', 3),
                ('Check the "Enable Stealth Mode." checkbox, then click "Next"', 5),
                ('Click "Finish" without installing any plug-in', 3),
            ]
            for goal, ms in wiz:
                for attempt in range(3):
                    r = ag.act("Setup Wizard", goal, ms)
                    if r and r.get("status") == "completed":
                        break
                    if not ag.win("Setup Wizard"):  # the click landed and the wizard closed under us
                        break
                    time.sleep(1.0)
                else:
                    raise AssertionError(f"wizard step failed: {goal}")
                time.sleep(1.0)
            assert ag.wait_gone("Setup Wizard", 60), "wizard did not close"

        with step("decline the update-available dialog (if shown)"):
            if ag.wait_win("New version", 12):
                r = ag.act("New version", 'Click "Cancel" to decline the update', 3)
                for _ in range(3):
                    if ag.wait_gone("New version", 1.5):
                        break
                    ag.click("New version", FALLBACK_XY["update_cancel"])
                    time.sleep(1.5)
            else:
                log("  no update dialog appeared")
            assert ag.wait_win("- OrcaSlicer", 20), "main window missing"

        with step("import the STL (Ctrl+I, type path in the GTK file chooser)"):
            for _ in range(3):
                ag.hotkey("- OrcaSlicer", ["ctrl", "i"])  # tool reports an error here even though the dialog opens
                if ag.wait_win("Choose one or more files", 6):
                    break
            assert ag.win("Choose one or more files"), "import dialog did not open"
            res = ag.call("cua_file_dialog", {**ag.target(ag.win("- OrcaSlicer")), "path": str(stl), "mode": "open", "wait_ms": 5000})
            log(f"  cua_file_dialog(import): {res.get('status')} closed={res.get('dialog_closed')}")
            assert ag.wait_win("calibration_cube", 25), "model not loaded (title never changed)"
            time.sleep(2.0)

        with step("choose process profile 0.20mm Standard"):
            for attempt in range(3):
                ag.act("- OrcaSlicer", 'Click the process profile dropdown showing "0.08mm Extra Fine @MyMarlin"', 3)
                popup = ag.wait_win("orca-slicer", 3)
                if not popup:  # cua_act reports 'unconfirmed' even when it worked; re-open natively if needed
                    ag.click("- OrcaSlicer", FALLBACK_XY["process_combo"])
                    popup = ag.wait_win("orca-slicer", 3)
                if popup:
                    # popup list is a separate X11 window cua_act cannot activate: click by screen position
                    ag.click("- OrcaSlicer", FALLBACK_XY["process_0_20_standard"])
                    time.sleep(1.5)
                    if not ag.win("orca-slicer"):
                        break
            time.sleep(1.0)

        with step("slice the plate"):
            goals = ['Click the "Slice plate" button', 'Click "Slice plate"', 'Click "Slice plate"',
                     'Click the "Slice plate" button']
            for g in goals:
                r = ag.act("- OrcaSlicer", g, 3)
                if r and r.get("status") == "completed":
                    break
                time.sleep(1.0)
            else:
                log("  cua_act could not click 'Slice plate' (low confidence every time): native click fallback")
                ag.fallbacks.append("slice_plate")
                ag.click("- OrcaSlicer", FALLBACK_XY["slice_plate"])
            # wx buttons carry no enabled/disabled state in the tree, so cua_wait_for element_enabled cannot see
            # the slice finish (measured: always times out). The export retry loop below is the real wait.
            time.sleep(7.0)

        with step("export G-code (Save dialog, type output path)"):
            for _ in range(5):
                ag.act("- OrcaSlicer", 'Click "Export G-code file"', 3)  # reports action_error but the click lands
                if ag.wait_win("Save G-code file", 5):
                    break
                time.sleep(2.0)  # export button is disabled until slicing finished
            assert ag.win("Save G-code file"), "save dialog did not open"
            res = ag.call("cua_file_dialog", {**ag.target(ag.win("- OrcaSlicer")), "path": str(gcode), "mode": "save", "wait_ms": 5000})
            log(f"  cua_file_dialog(export): {res.get('status')} closed={res.get('dialog_closed')} file={res.get('file_exists')}")
            ag.call("cua_wait_for", {"file_stable": str(gcode), "stable_ms": 1000, "timeout_ms": 30000})
            time.sleep(2.5)  # let the "exported" toast render for the recording

        with step("ground truth: inspect the exported file"):
            assert gcode.exists(), f"no G-code at {gcode}"
            txt = gcode.read_text(errors="replace")
            size = gcode.stat().st_size
            layers = len(re.findall(r"^;LAYER_CHANGE", txt, re.M))
            extrusions = len(re.findall(r"^G1 [^;\n]*E-?\.?\d", txt, re.M))
            lh = re.search(r"^; layer_height = ([\d.]+)", txt, re.M)
            profile = re.search(r"^; print_settings_id = (.+)$", txt, re.M)
            printer = re.search(r"^; printer_settings_id = (.+)$", txt, re.M)
            zs = [float(z) for z in re.findall(r"^;Z:([\d.]+)", txt, re.M)]
            expected_layers = 100  # 20 mm cube / 0.2 mm
            checks = {
                "size > 10 kB": size > 10_000,
                "layer_height == 0.2": bool(lh) and abs(float(lh.group(1)) - 0.2) < 1e-9,
                "profile is 0.20mm Standard": bool(profile) and profile.group(1).startswith("0.20mm Standard"),
                "layer changes ~ 100": abs(layers - expected_layers) <= 2,
                "extrusion moves > 1000": extrusions > 1000,
                "model height 20 mm": bool(zs) and abs(max(zs) - 20.0) < 0.01,
            }
            log(f"  {gcode.name}: {size} bytes, {layers} layers, {extrusions} extrusion moves, "
                f"layer_height={lh.group(1) if lh else None}, profile={profile.group(1) if profile else None}, "
                f"printer={printer.group(1) if printer else None}")
            for k, v in checks.items():
                log(f"  [{'PASS' if v else 'FAIL'}] {k}")
            ok = all(checks.values())
    except Exception as e:  # noqa: BLE001
        log(f"ERROR: {type(e).__name__}: {e}")
        ok = False
    finally:
        if rec:
            rec.stop()
        if not args.keep:
            try:
                ag.call("cua_sandbox_destroy", {"name": args.name})
            except Exception:  # noqa: BLE001
                pass
            shutil.rmtree(base, ignore_errors=True)
        else:
            log(f"kept sandbox {args.name!r} and {base}")
        cli.close()
    total = time.perf_counter() - T0
    log("native-tool fallbacks used: " + (", ".join(ag.fallbacks) or "none"))
    log("cua_act calls: " + ", ".join(f"{a['status']}" for a in ag.acts))
    log(f"RESULT: {'PASS' if ok else 'FAIL'} in {total:.1f}s")
    print("EXAMPLE_RESULT " + json.dumps({"pass": bool(ok), "seconds": round(total, 1),
          "native_fallback_steps": ag.native_inputs, "cua_act_calls": len(ag.acts)}), flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
