#!/usr/bin/env python3
"""Use case: "make a simple part in CAD and export it for 3D printing".

Task given to the agent:
    Create a 40 x 20 x 10 mm box with a 6 mm hole through the centre and
    export it as STL.

The real FreeCAD GUI runs inside a private nested Hyprland sandbox (Tier 2)
with a throw-away HOME. Everything is done through the MCP bridge
(bin/omarchy-cua-mcp): cua_act for the first-run page, native cua-driver
tools (run_steps with element tokens / pixels / keys) where cua_act cannot
do a step. FreeCAD's Python console, CLI flags, config files and D-Bus are
never used to build or export the part.

Ground truth is read independently from the exported STL (stdlib parser):
bounding box 40 x 20 x 10 mm, volume of box minus a 6 mm cylinder, and
vertices on a 3 mm radius around the centre axis.

Usage:  run.py [--keep] [--record out.mp4] [--name sandbox-name]
Exit code 0 = ground truth passed, 1 = failed.
"""
from __future__ import annotations

import argparse
import json
import math
import os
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
from e2e_benchmark import McpClient  # noqa: E402

W, H = 1280, 720
T0 = time.perf_counter()
NOTES: list[str] = []  # honest log of every fallback used


def say(msg: str) -> None:
    print(f"[{time.perf_counter() - T0:6.1f}s] {msg}", flush=True)


# --------------------------------------------------------------------------- STL ground truth
def read_stl(path: Path):
    """Return a list of triangles ((x,y,z),(x,y,z),(x,y,z)) from a binary or ASCII STL."""
    data = path.read_bytes()
    tris = []
    if data[:5].lower() == b"solid" and b"facet" in data[:400]:
        nums = re.findall(rb"vertex\s+(\S+)\s+(\S+)\s+(\S+)", data)
        v = [tuple(float(c) for c in n) for n in nums]
        tris = [tuple(v[i : i + 3]) for i in range(0, len(v) - 2, 3)]
    else:
        (n,) = struct.unpack_from("<I", data, 80)
        off = 84
        for _ in range(n):
            f = struct.unpack_from("<12fH", data, off)
            off += 50
            tris.append((f[3:6], f[6:9], f[9:12]))
    return tris


def stl_metrics(path: Path) -> dict:
    tris = read_stl(path)
    pts = [p for t in tris for p in t]
    lo = [min(p[i] for p in pts) for i in range(3)]
    hi = [max(p[i] for p in pts) for i in range(3)]
    vol = 0.0
    for a, b, c in tris:
        vol += (
            a[0] * (b[1] * c[2] - b[2] * c[1])
            - a[1] * (b[0] * c[2] - b[2] * c[0])
            + a[2] * (b[0] * c[1] - b[1] * c[0])
        ) / 6.0
    cx = (lo[0] + hi[0]) / 2
    cy = (lo[1] + hi[1]) / 2
    ring = [p for p in pts if abs(math.hypot(p[0] - cx, p[1] - cy) - 3.0) < 0.05]
    return {
        "triangles": len(tris),
        "size": [round(hi[i] - lo[i], 3) for i in range(3)],
        "volume": abs(vol),
        "hole_ring_vertices": len(ring),
        "hole_ring_z": sorted({round(p[2] - lo[2], 2) for p in ring}),
    }


def check_ground_truth(path: Path) -> tuple[bool, str]:
    if not path.is_file() or path.stat().st_size == 0:
        return False, f"{path} does not exist or is empty"
    m = stl_metrics(path)
    want_vol = 40 * 20 * 10 - math.pi * 3**2 * 10  # 7717.3
    probs = []
    for got, want, name in zip(m["size"], (40, 20, 10), "XYZ"):
        if abs(got - want) > 0.05:
            probs.append(f"bbox {name}={got} want {want}")
    # a tessellated cylinder is slightly smaller than the true one; allow 1 percent
    if abs(m["volume"] - want_vol) > 0.01 * want_vol:
        probs.append(f"volume {m['volume']:.1f} want {want_vol:.1f}")
    if m["hole_ring_vertices"] < 8 or len(m["hole_ring_z"]) < 2:
        probs.append("no 3 mm radius hole through the centre found")
    return (not probs), f"{m} {'; '.join(probs)}"


# --------------------------------------------------------------------------- recording
class Recorder:
    """grim -> ffmpeg recorder of the nested HEADLESS output only (never the real monitors)."""

    def __init__(self, env: dict, out: str, fps: int = 15):
        self.env, self.out, self.fps = env, out, fps
        self._stop = threading.Event()

    def start(self) -> None:
        self.th = threading.Thread(target=self._run, daemon=True)
        self.th.start()

    def _run(self) -> None:
        last = subprocess.run(["grim", "-t", "ppm", "-"], env=self.env, capture_output=True).stdout
        ff = subprocess.Popen(
            ["ffmpeg", "-y", "-f", "image2pipe", "-vcodec", "ppm", "-r", str(self.fps), "-i", "-",
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", self.out],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        nxt = time.perf_counter()
        while not self._stop.is_set():
            try:
                p = subprocess.run(["grim", "-t", "ppm", "-"], env=self.env, capture_output=True, timeout=1.5)
                if p.returncode == 0 and p.stdout:
                    last = p.stdout
            except Exception:
                pass
            try:
                ff.stdin.write(last)
            except BrokenPipeError:
                break
            nxt += 1 / self.fps
            time.sleep(max(0.0, nxt - time.perf_counter()))
        try:
            ff.stdin.close()
        except Exception:
            pass
        ff.wait(timeout=30)

    def stop(self) -> None:
        self._stop.set()
        self.th.join(timeout=40)


def wait_until_painted(senv: dict, quiet_s: float = 2.0, timeout: float = 90.0) -> None:
    """Wait until FreeCAD's start-up animation is over (screen unchanged for `quiet_s`).

    Pixels only, on purpose: asking FreeCAD for its accessibility tree while it is still
    starting can deadlock it (see README), so the first AT-SPI read happens after this."""
    t0 = time.perf_counter()
    last, since = b"", time.perf_counter()
    while time.perf_counter() - t0 < timeout:
        png = subprocess.run(["grim", "-t", "ppm", "-"], env=senv, capture_output=True).stdout
        if png != last:
            last, since = png, time.perf_counter()
        elif time.perf_counter() - since >= quiet_s and time.perf_counter() - t0 > 4:
            say(f"FreeCAD painted and idle after {time.perf_counter() - t0:.1f}s")
            return
        time.sleep(0.4)
    raise RuntimeError("FreeCAD never settled")


# --------------------------------------------------------------------------- the agent
class Agent:
    def __init__(self, cli: McpClient, sandbox: str, session: str):
        self.cli, self.sb, self.session = cli, sandbox, session
        self.pid = self.wid = 0
        self.native_inputs = 0  # individual native input actions (clicks, keys, typing, scrolls, drags) sent without cua_act
        self.act_calls = 0
        self.backend = None  # "x11" once FreeCAD runs under XWayland (QT_QPA_PLATFORM=xcb)

    def call(self, tool: str, **args):
        args.setdefault("sandbox", self.sb)
        if self.backend:
            args.setdefault("backend", self.backend)
        r = self.cli.call(tool, args)
        return r.get("structuredContent") or r

    def check(self) -> None:
        """Raise Frozen if Hyprland shows its 'Application Not Responding' dialog and it does not go away."""
        if frozen(self):
            time.sleep(5)
            if frozen(self):
                raise Frozen("Application Not Responding dialog")

    def target(self, **extra):
        return dict(pid=self.pid, window_id=self.wid, **extra)

    # -- System-1 goal
    def act(self, goal: str, expect: str = "completed", tries: int = 3, **kw) -> dict:
        """Run one cua_act goal; an `escalate_system2` (nothing executed) is retried a few times."""
        for attempt in range(1, tries + 1):
            t = time.perf_counter()
            r = self.call("cua_act", goal=goal, **self.target(), **kw)
            self.act_calls += 1
            if "status" not in r:
                raise RuntimeError(f"cua_act returned {str(r)[:300]}")
            steps = [x.get("target_label") or x.get("action_kind") for x in r.get("trace", [])]
            say(f"cua_act {r.get('status'):<17} {time.perf_counter() - t:4.1f}s  {goal!r}  trace={steps}")
            if r.get("status") == expect:
                return r
            self.check()
            if r.get("status") != "escalate_system2" or attempt == tries:
                raise RuntimeError(f"cua_act status {r.get('status')}: {r.get('reason')}")
            NOTES.append(f"cua_act retried after escalate_system2: {goal!r}")
            time.sleep(1.5)
        raise AssertionError

    # -- native driver tools
    def look(self, window_id: int | None = None) -> dict:
        """A pixel click needs a prior read WITH a screenshot of the same window."""
        return self.call("get_window_state", pid=self.pid, window_id=window_id or self.wid,
                         include_screenshot=True, include_accessibility_tree=False)

    def steps(self, steps: list, window_id: int | None = None, delay_ms: int = 0) -> dict:
        args = dict(pid=self.pid, window_id=window_id or self.wid, delivery_mode="foreground", steps=steps)
        if delay_ms:
            args["delay_ms"] = delay_ms
        r = self.call("run_steps", **args)
        self.native_inputs += len(steps)
        if not r.get("ok"):
            self.check()
            raise RuntimeError(f"run_steps failed: {str(r)[:400]}")
        return r

    def click(self, x: int, y: int, window_id: int | None = None) -> None:
        self.look(window_id)
        self.steps([{"tool": "click", "args": {"x": x, "y": y}}], window_id)

    def find(self, query: str, role: str, label: str | None = None) -> str:
        """Element token of the first AT-SPI element matching role (and exact label)."""
        r = self.call("get_window_state", pid=self.pid, window_id=self.wid, include_screenshot=False,
                      timeout_ms=10000, query=query)
        for line in r.get("tree_markdown", "").splitlines():
            m = re.match(r'\s*- \[(\d+)\] (.+?) "(.*?)"', line)
            if m and m.group(2) == role and (label is None or m.group(3) == label):
                return f"{r['snapshot_id']}:{m.group(1)}"
        self.check()
        raise RuntimeError(f"no {role} {label or query!r} in the accessibility tree")

    def press(self, name: str, role: str = "push button") -> None:
        tok = self.find(name, role, name)
        self.steps([{"tool": "click", "args": {"element_token": tok}}])

    def set_prop(self, y: int, value: str) -> None:
        """Edit a value cell in FreeCAD's property editor (a custom Qt delegate: pixels + keys only)."""
        self.look()
        self.steps([{"tool": "double_click", "args": {"x": 180, "y": y}},
                    {"tool": "hotkey", "args": {"keys": ["ctrl", "a"]}},
                    {"tool": "type_text", "args": {"text": value}},
                    {"tool": "press_key", "args": {"key": "Return"}}], delay_ms=250)

    def refresh_wid(self) -> None:
        """Under XWayland the window id returned by cua_launch_app can be FreeCAD's splash window;
        re-resolve the main window (largest window of the pid) from list_windows."""
        mine = [w for w in self.windows(self.backend) if int(w.get("pid", -1)) == self.pid and w.get("app_name") != "hyprland-dialog"]
        if mine:
            self.wid = int(max(mine, key=lambda w: w["width"] * w["height"])["window_id"])

    def windows(self, only: str | None = None) -> list[dict]:
        out = []
        for be in ((only,) if only else ("wayland", "x11")):
            try:
                out += self.cli.call("list_windows", {"sandbox": self.sb, "backend": be})["structuredContent"]["windows"]
            except Exception:  # noqa: BLE001
                pass
        return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true", help="leave the sandbox (and FreeCAD) running")
    ap.add_argument("--record", metavar="OUT.mp4", help="record the nested sandbox output")
    ap.add_argument("--name", default=f"sc-freecad-{os.getpid()}", help="sandbox name (unique prefix sc-)")
    args = ap.parse_args()

    work = Path(tempfile.mkdtemp(prefix="freecad-box-", dir=os.environ.get("TMPDIR", "/tmp")))
    home, out_dir = work / "home", work / "out"
    out_dir.mkdir(parents=True)
    stl = out_dir / "box_with_hole.stl"
    launcher = work / "launch-freecad.sh"
    # Clean HOME/XDG dirs so no personal config, recent files or accounts appear (first-run page included).
    # Accessibility is switched OFF for FreeCAD: with the AT-SPI bridge on, FreeCAD froze ("Application Not
    # Responding") within ~30 s of GUI work whenever cua-driver read or acted through its accessibility tree;
    # pixels + OCR + keyboard work reliably (see README).
    launcher.write_text(f"""#!/bin/sh
export HOME={home} XDG_CONFIG_HOME={home}/.config XDG_DATA_HOME={home}/.local/share XDG_CACHE_HOME={home}/.cache
mkdir -p "$HOME" "$XDG_CONFIG_HOME" "$XDG_DATA_HOME" "$XDG_CACHE_HOME"
unset QT_ACCESSIBILITY QT_LINUX_ACCESSIBILITY_ALWAYS_ON ACCESSIBILITY_ENABLED GTK_A11Y
export NO_AT_BRIDGE=1
cd {out_dir}
exec /usr/bin/freecad
""")
    launcher.chmod(0o755)

    cli = McpClient()
    ag = Agent(cli, args.name, "freecad-agent")
    ok = False
    detail = ""
    attempts = 0
    rec = None
    try:
        for attempts in range(1, MAX_ATTEMPTS + 1):
            # every attempt gets a brand-new sandbox: a frozen FreeCAD leaves its nested compositor unusable
            sb = args.name if attempts == 1 else f"{args.name}-r{attempts}"
            ag.sb = sb
            shutil.rmtree(home, ignore_errors=True)
            rec_tmp = f"{args.record}.attempt{attempts}.mp4" if args.record else None
            try:
                t = time.perf_counter()
                meta = cli.call("cua_sandbox_create", {"name": sb, "width": W, "height": H, "show_cursor": True})["structuredContent"]
                say(f"attempt {attempts}: sandbox {sb} created in {time.perf_counter() - t:.1f}s")
                senv = dict(os.environ, XDG_RUNTIME_DIR=meta["runtime_dir"], WAYLAND_DISPLAY=meta["wayland_display"],
                            HYPRLAND_INSTANCE_SIGNATURE=meta["hypr_sig"])
                # named agent session with the animated cursor (as in the demo recorders)
                ag.call("start_session", session=ag.session)
                ag.call("set_agent_cursor_motion", session=ag.session, style="signature_arc", timing="fixed",
                        glide_duration_ms=110, dwell_after_click_ms=15,
                        effects={"trail": "on", "glow": "on", "ripple": "on", "squish": "on"})
                if rec_tmp:
                    rec = Recorder(senv, rec_tmp)
                    rec.start()
                t = time.perf_counter()
                la = cli.call("cua_launch_app", {"app": str(launcher), "sandbox": sb, "wait_sec": 40})["structuredContent"]
                ag.pid, ag.wid = int(la["pid"]), int(la["window_id"])
                say(f"FreeCAD launched pid={ag.pid} window={ag.wid} in {time.perf_counter() - t:.1f}s")
                pipeline(ag, senv, stl, out_dir)
                break
            except Frozen as exc:
                say(f"FreeCAD froze ({exc}); throwing the sandbox away and starting over")
                NOTES.append(f"attempt {attempts}: FreeCAD froze ({exc}); restarted in a new sandbox")
                if rec:
                    rec.stop()
                    rec = None
                    Path(rec_tmp).unlink(missing_ok=True)
                try:
                    cli.call("cua_sandbox_destroy", {"name": sb})
                except Exception:  # noqa: BLE001
                    pass
                if attempts == MAX_ATTEMPTS:
                    raise RuntimeError("FreeCAD froze on every attempt")

        # ground truth
        ok, detail = check_ground_truth(stl)
        say(f"GROUND TRUTH {'PASS' if ok else 'FAIL'}: {detail}")
    except Exception as exc:  # noqa: BLE001
        say(f"ERROR: {exc}")
        detail = str(exc)
    finally:
        if rec:
            time.sleep(1.0)
            rec.stop()
            if args.record and ok:
                shutil.move(rec_tmp, args.record)
                say(f"recording saved to {args.record}")
        for n in NOTES:
            say(f"note: {n}")
        if args.keep:
            say(f"--keep: sandbox {ag.sb} left running (work dir {work})")
        else:
            try:
                cli.call("cua_sandbox_destroy", {"name": ag.sb})
            except Exception as exc:  # noqa: BLE001
                say(f"sandbox destroy failed: {exc}")
            shutil.rmtree(work, ignore_errors=True)
        cli.close()
    say(f"total {time.perf_counter() - T0:.1f}s, FreeCAD starts: {attempts}  ->  {'PASS' if ok else 'FAIL'}")
    print("EXAMPLE_RESULT " + json.dumps({"pass": bool(ok), "seconds": round(time.perf_counter() - T0, 1),
                                          "native_fallback_steps": ag.native_inputs, "cua_act_calls": ag.act_calls,
                                          "freecad_starts": attempts}), flush=True)
    return 0 if ok else 1


class Frozen(Exception):
    """FreeCAD stopped answering (Hyprland shows its own 'Application Not Responding' dialog)."""


MAX_ATTEMPTS = 4


def frozen(ag: Agent) -> bool:
    return any(w.get("app_name") == "hyprland-dialog" for w in ag.windows())


def wait_title(ag: Agent, needle: str, timeout: float = 40.0) -> None:
    """Poll the window title (no accessibility read) until it contains `needle`."""
    t0 = time.perf_counter()
    stuck = 0
    while time.perf_counter() - t0 < timeout:
        ws = ag.windows()
        if any(needle in (w.get("title") or "") for w in ws if w.get("app_name") != "hyprland-dialog"):
            return
        stuck = stuck + 1 if any(w.get("app_name") == "hyprland-dialog" for w in ws) else 0
        if stuck >= 12:  # ~6 s of 'Application Not Responding'
            raise Frozen(f"waiting for title {needle!r}")
        time.sleep(0.5)
    raise Frozen(f"title {needle!r} never appeared")


def pipeline(ag: Agent, senv: dict, stl: Path, out_dir: Path) -> None:
    wait_until_painted(senv)
    ag.refresh_wid()
    ag.check()

    # 1. first-run Welcome page (the real app's first-run screen): System-1 goals through cua_act
    ag.act('Click the "FreeCAD Light" theme check box')
    # (the page's "Done" button lies below/right of the visible 1280x720 area and cua_act, which
    #  only had pixels here, could not reach it: it scrolled twice and was stopped by its anti-loop
    #  guard. The page is harmless; it just stays on its own "Start" tab.)
    NOTES.append("Welcome page: theme chosen with cua_act; 'Done' button is off-screen at 1280x720 and unreachable without an accessibility tree")
    time.sleep(2.0)
    ag.check()

    # 2. new empty document. Ctrl+N: the "Empty File" tile and the other Start-page tiles are not
    #    reliably hit by cua_act (see README).
    ag.look()
    ag.steps([{"tool": "hotkey", "args": {"keys": ["ctrl", "n"]}}])
    wait_title(ag, "Unnamed")
    time.sleep(2.0)

    # 3. Part workbench. The workbench combo is a Qt drop-down: while its popup is open the driver
    #    refuses every further input (see README), so the combo is driven with one mouse-wheel tick.
    NOTES.append("workbench switch: native scroll step on the combo (popups cannot be completed)")
    ag.look()
    ag.steps([{"tool": "scroll", "args": {"x": 385, "y": 42, "direction": "down", "amount": 1}}])
    time.sleep(2.0)
    ag.check()
    say("workbench switched (Part)")

    # 4. primitives: icon-only toolbar buttons at fixed positions (not in OCR, no accessibility tree)
    NOTES.append("Cube/Cylinder/Cut: native pixel clicks on icon-only toolbar buttons (cua_act has no label to target)")
    ag.click(28, 120)        # Cube
    time.sleep(1.2)
    ag.click(90, 188)        # select Cube in the model tree
    # give the property editor more room: drag the splitter up
    ag.steps([{"tool": "drag", "args": {"from_x": 130, "from_y": 403, "to_x": 130, "to_y": 235}}])
    time.sleep(0.8)
    ag.set_prop(428, "40")   # Length
    ag.set_prop(450, "20")   # Width  (Height stays at the default 10 mm)
    say("box set to 40 x 20 x 10")

    ag.click(62, 120)        # Cylinder
    time.sleep(1.2)
    ag.click(90, 207)        # select Cylinder in the tree
    time.sleep(0.6)
    ag.set_prop(428, "3")    # Radius  (6 mm hole)
    ag.set_prop(450, "12")   # Height  (longer than the box so the cut is clean)
    ag.click(8, 361)         # expand Placement
    time.sleep(0.5)
    ag.click(20, 427)        # expand Position
    time.sleep(0.5)
    ag.set_prop(450, "20")   # x = box centre
    ag.set_prop(472, "10")   # y = box centre
    ag.set_prop(494, "-1")   # z, so the 12 mm cylinder pokes out of both faces
    say("cylinder set to r=3 at the centre")
    ag.check()

    # 5. boolean cut: select Cube, extend the selection with shift+Down to Cylinder, press Cut
    ag.look()
    ag.steps([{"tool": "click", "args": {"x": 90, "y": 188}},
              {"tool": "hotkey", "args": {"keys": ["shift", "Down"]}}], delay_ms=300)
    time.sleep(0.6)
    ag.click(997, 120)       # Part > Boolean > Cut
    time.sleep(2.5)
    ag.check()
    say("boolean cut done")

    # 6. File > Export (Ctrl+E) opens a Qt file dialog in its own window. cua_file_dialog types the path and
    #    confirms it (path + Return in ONE step, so the filename-completer popup cannot swallow the key), then
    #    cua_files_changed / cua_wait_for report what was produced and wait until the export finished writing.
    mark = ag.call("cua_files_changed", directory=str(out_dir))["token"]
    ag.look()
    # select only the Cut result (export writes the selection)
    ag.steps([{"tool": "click", "args": {"x": 90, "y": 188}},
              {"tool": "hotkey", "args": {"keys": ["ctrl", "e"]}}], delay_ms=400)
    res = ag.call("cua_file_dialog", pid=ag.pid, path=str(stl), mode="save", wait_ms=10000, strategy="name_first")
    say(f"cua_file_dialog: {res.get('status')} (dialog closed={res.get('dialog_closed')}, file exists={res.get('file_exists')})")
    if not res.get("completed"):
        raise RuntimeError(f"export dialog not completed: {res.get('reason')}")
    w = ag.call("cua_wait_for", file_stable=str(stl), stable_ms=1000, timeout_ms=30000)
    say(f"cua_wait_for file_stable: {w.get('status')} after {w.get('waited_ms')} ms")
    produced = ag.call("cua_files_changed", directory=str(out_dir), token=mark)
    say("files produced: " + ", ".join(f"{Path(f['path']).name} ({f['size']} bytes)" for f in produced.get("created", [])))


if __name__ == "__main__":
    sys.exit(main())
