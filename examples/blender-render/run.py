#!/usr/bin/env python3
"""
Use case: set up and render a frame in the real Blender GUI, driven only through the Agent CUA MCP bridge.

Task given to the agent:
  "In the default scene set the render resolution to 640 x 360, switch the render engine to Workbench,
   set the output to PNG in the given temp folder, render the image and save it."

Blender draws its whole UI with OpenGL and exposes no accessibility tree, so everything here is
OCR (cua_locate), pixel targeting (click / move_cursor), hotkeys and typing. Every call that went to
cua_act is a probe whose result is reported honestly; the steps that cua_act could not do are done with
native tools and are listed in the summary.

Ground truth (independent of the tool): the PNG in the output folder is a valid PNG, exactly 640 x 360,
with non-trivial content. Exit code 0 only if that holds.

Usage: run.py [--keep] [--record out.mp4] [--name sandbox-name]
Needs: blender, grim + ffmpeg (only for --record and the pixel checks), tesseract (used by the bridge).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tests"))
from e2e_benchmark import McpClient  # noqa: E402
from engine.workspace_mgr import load_sandbox, sandbox_env  # noqa: E402

T0 = time.perf_counter()
TIMINGS: list[tuple[str, float, str]] = []
FALLBACKS: list[str] = []
ACT_PROBES: list[dict] = []


def log(msg: str) -> None:
    print(f"[{time.perf_counter() - T0:6.1f}s] {msg}", flush=True)


class Step:
    def __init__(self, name: str, route: str):
        self.name, self.route = name, route

    def __enter__(self):
        self.t = time.perf_counter()
        log(f"STEP {self.name}  ({self.route})")
        return self

    def __exit__(self, et, ev, tb):
        dt = time.perf_counter() - self.t
        TIMINGS.append((self.name, dt, self.route))
        log(f"     done in {dt:.1f}s" + ("  FAILED" if et else ""))


# ----------------------------------------------------------------------------- recording
class Rec:
    """Grab frames from the nested HEADLESS sandbox output only (never the real monitors)."""

    def __init__(self, senv, out, fps=15):
        self.senv, self.out, self.fps = senv, out, fps
        self._stop = threading.Event()
        self.ready = threading.Event()

    def start(self):
        self.th = threading.Thread(target=self._run, daemon=True)
        self.th.start()
        self.ready.wait(10)

    def _grab(self):
        p = subprocess.run(["grim", "-t", "ppm", "-"], env=self.senv, capture_output=True, timeout=2)
        return p.stdout if p.returncode == 0 else b""

    def _run(self):
        last = self._grab()
        ff = subprocess.Popen(
            ["ffmpeg", "-y", "-f", "image2pipe", "-vcodec", "ppm", "-r", str(self.fps), "-i", "-",
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p", self.out],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.ready.set()
        nxt = time.perf_counter()
        while not self._stop.is_set():
            try:
                g = self._grab()
                if g:
                    last = g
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

    def stop(self):
        self._stop.set()
        self.th.join(timeout=40)


# ----------------------------------------------------------------------------- PNG ground truth (stdlib only)
def png_info(path: Path) -> dict:
    data = path.read_bytes()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a PNG (bad signature)")
    pos, idat, ihdr = 8, b"", None
    while pos < len(data):
        n, typ = struct.unpack(">I4s", data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + n]
        if typ == b"IHDR":
            ihdr = struct.unpack(">IIBBBBB", body)
        elif typ == b"IDAT":
            idat += body
        pos += 12 + n
    w, h, depth, ctype, _c, _f, interlace = ihdr
    info = {"width": w, "height": h, "bit_depth": depth, "color_type": ctype, "interlace": interlace}
    if depth != 8 or interlace != 0 or ctype not in (2, 6):
        return info
    bpp = 3 if ctype == 2 else 4
    raw = zlib.decompress(idat)
    stride = w * bpp
    prev = bytearray(stride)
    colors: set[bytes] = set()
    off = 0
    for _ in range(h):
        ft = raw[off]
        line = bytearray(raw[off + 1:off + 1 + stride])
        off += 1 + stride
        if ft == 1:
            for i in range(bpp, stride):
                line[i] = (line[i] + line[i - bpp]) & 255
        elif ft == 2:
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 255
        elif ft == 3:
            for i in range(stride):
                a = line[i - bpp] if i >= bpp else 0
                line[i] = (line[i] + ((a + prev[i]) >> 1)) & 255
        elif ft == 4:
            for i in range(stride):
                a = line[i - bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i - bpp] if i >= bpp else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if pa <= pb and pa <= pc else (b if pb <= pc else c)
                line[i] = (line[i] + pr) & 255
        for x in range(0, stride, bpp):
            colors.add(bytes(line[x:x + bpp]))
        prev = line
    info["distinct_colors"] = len(colors)
    return info


# ----------------------------------------------------------------------------- bridge helpers
class Agent:
    def __init__(self, sandbox: str):
        self.sb = sandbox
        self.c = McpClient()
        self.pid = 0
        self._read: dict[int, tuple] = {}  # window_id -> bounds tuple at last get_window_state

    NATIVE_INPUT_TOOLS = ("click", "double_click", "right_click", "type_text", "press_key", "hotkey", "drag", "scroll")
    native_inputs = 0  # actual native input calls (click, type_text, press_key, hotkey ...), counted per call

    def call(self, tool: str, **args):
        if tool in self.NATIVE_INPUT_TOOLS:
            self.native_inputs += 1
        if not tool.startswith("cua_sandbox_"):
            args.setdefault("sandbox", self.sb)
        sc = self.c.call(tool, args).get("structuredContent") or {}
        if sc.get("status") == "refused" or (sc.get("code") and not sc.get("ok", True)):
            raise RuntimeError(f"{tool} refused: {str(sc)[:300]}")
        return sc

    def windows(self) -> list[dict]:
        return self.call("list_windows")["windows"]

    def window(self, wid: int) -> dict | None:
        return next((w for w in self.windows() if w["window_id"] == wid), None)

    def wait_window(self, pred, timeout=30.0):
        end = time.time() + timeout
        while time.time() < end:
            for w in self.windows():
                if pred(w):
                    return w
            time.sleep(0.4)
        raise TimeoutError("window did not appear")

    def read(self, wid: int) -> tuple[int, int]:
        """get_window_state is required before pixel clicks; also yields the window origin."""
        w = self.window(wid)
        key = (w["x"], w["y"], w["width"], w["height"])
        if self._read.get(wid) != key:
            self.call("get_window_state", pid=self.pid, window_id=wid)
            self._read[wid] = key
        return w["x"], w["y"]

    # Blender only activates a widget after it has seen the pointer there, so hover first and click second.
    def hover_click(self, wid: int, sx: int, sy: int, settle=0.25, after=0.45):
        ox, oy = self.read(wid)
        self.call("move_cursor", scope="desktop", x=sx, y=sy)  # moves the SANDBOX pointer only
        time.sleep(settle)
        self.call("click", pid=self.pid, window_id=wid, x=sx - ox, y=sy - oy)
        time.sleep(after)

    def hover(self, sx: int, sy: int, settle=0.3):
        self.call("move_cursor", scope="desktop", x=sx, y=sy)
        time.sleep(settle)

    def key(self, wid: int, key: str):
        self.call("press_key", pid=self.pid, window_id=wid, key=key)

    def hotkey(self, wid: int, *keys: str):
        self.call("hotkey", pid=self.pid, window_id=wid, keys=list(keys))

    def type(self, wid: int, text: str):
        self.call("type_text", pid=self.pid, window_id=wid, text=text)

    def locate(self, wid: int, target: str, ocr="always") -> dict | None:
        r = self.call("cua_locate", pid=self.pid, window_id=wid, target=target, use_ocr=ocr)
        return r.get("candidate") if r.get("found") else None

    def wait_text(self, wid: int, target: str, timeout=6.0) -> dict | None:
        """OCR is per-frame and can miss a label on one pass, so poll a few times."""
        end = time.time() + timeout
        while True:
            c = self.locate(wid, target)
            if c or time.time() > end:
                return c
            time.sleep(0.6)

    def probe_act(self, wid: int, goal: str, **extra) -> str:
        """Run a cua_act goal and record what it really did. Its result is never trusted for pass/fail."""
        r = self.call("cua_act", pid=self.pid, window_id=wid, goal=goal, max_steps=4, hover_before_click=True, **extra)
        ACT_PROBES.append({"goal": goal, "status": r.get("status"), "steps": r.get("steps_executed"),
                           "reason": (r.get("reason") or "")[:90], "ms": r.get("elapsed_ms")})
        log(f"     cua_act probe -> {r.get('status')} after {r.get('steps_executed')} step(s): {(r.get('reason') or '')[:80]}")
        return r.get("status", "")


def pixel(senv, x: int, y: int) -> tuple[int, int, int]:
    """Read one pixel of the sandbox output (used only to see whether a Blender field is in edit mode)."""
    p = subprocess.run(["grim", "-g", f"{x},{y} 1x1", "-t", "ppm", "-"], env=senv, capture_output=True, timeout=5)
    px = p.stdout[-3:]
    return px[0], px[1], px[2]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true", help="leave the sandbox and temp dir in place")
    ap.add_argument("--record", metavar="OUT.mp4", help="record the sandbox output while running")
    ap.add_argument("--name", default="sc-blender-render", help="sandbox name (unique prefix)")
    ap.add_argument("--width", type=int, default=1280)
    ap.add_argument("--height", type=int, default=720)
    a = ap.parse_args()
    if (a.width, a.height) != (1280, 720):
        print("note: the pixel coordinates below are tuned for 1280x720", file=sys.stderr)

    tmp = Path(tempfile.mkdtemp(prefix="blender-render-"))
    outdir = tmp / "out"
    home = tmp / "home"
    outdir.mkdir()
    (home / "config").mkdir(parents=True)
    launcher = tmp / "launch-blender.sh"
    launcher.write_text(
        "#!/bin/sh\n"
        f"export HOME={home} XDG_CONFIG_HOME={home}/config XDG_DATA_HOME={home}/data XDG_CACHE_HOME={home}/cache\n"
        f"cd {home}\n"
        "exec /usr/bin/blender\n")
    launcher.chmod(0o755)

    ag = Agent(a.name)
    rec = None
    ok = False
    try:
        with Step("create sandbox", "cua_sandbox_create"):
            ag.call("cua_sandbox_create", name=a.name, width=a.width, height=a.height, show_cursor=True)
            senv = sandbox_env(load_sandbox(a.name))
            try:
                ag.call("set_agent_cursor_motion", style="signature_arc", timing="fixed", glide_duration_ms=140,
                        dwell_after_click_ms=20, effects={"trail": "on", "glow": "on", "ripple": "on", "squish": "on"})
            except Exception:
                pass
        if a.record:
            rec = Rec(senv, a.record)
            rec.start()
            log(f"recording sandbox output to {a.record}")

        with Step("launch Blender (clean HOME)", "cua_launch_app"):
            r = ag.call("cua_launch_app", app=str(launcher), sandbox=a.name)
            ag.pid, main_wid = r["pid"], r["window_id"]
            time.sleep(2.5)  # splash screen finishes drawing

        with Step("splash screen: Continue", "cua_act probe + pixel click"):
            ag.probe_act(main_wid, 'Click the "Continue" button on the splash screen')
            FALLBACKS.append("splash Continue button (white label on grey, OCR misses it): pixel click")
            # first run shows "Quick Setup" (Continue), then the normal splash page; Escape closes that one
            assert ag.wait_text(main_wid, "Quick Setup"), "Quick Setup splash not visible"
            ag.hover_click(main_wid, 640, 559)
            time.sleep(1.2)
            ag.key(main_wid, "Escape")
            time.sleep(0.9)
            assert not ag.locate(main_wid, "Recover Last Session"), "splash still open"
            FALLBACKS.append("normal splash after Quick Setup: Escape key")

        with Step("maximize Properties editor (Ctrl+Space)", "hover + hotkey"):
            FALLBACKS.append("maximize Properties editor: hover + Ctrl+Space")
            for attempt in range(4):
                ag.hover(1170 - attempt * 7, 600)
                ag.hotkey(main_wid, "ctrl", "space")
                time.sleep(0.6)
                # Ctrl+Space toggles, so only press again after OCR has had several looks at the result
                if ag.wait_text(main_wid, "Custom Properties", 5):
                    break
            assert ag.wait_text(main_wid, "Custom Properties", 3), "Properties editor did not maximize"

        with Step("open Output properties tab", "pixel click (icon only)"):
            FALLBACKS.append("Properties tab icons have no text: pixel click")
            ag.hover_click(main_wid, 16, 137)
            if not ag.locate(main_wid, "Frame Range"):
                ag.hover_click(main_wid, 16, 137)
            assert ag.locate(main_wid, "Frame Range"), "Output tab did not open"

        def edit_number(label: str, sx: int, sy: int, text: str):
            """Click a Blender numeric/text field until it is in edit mode, replace its content, confirm."""
            for _ in range(3):
                ag.hover_click(main_wid, sx, sy)
                if sum(pixel(senv, sx + 150, sy)) < 150:  # edit mode paints the field near-black
                    break
            ag.hotkey(main_wid, "ctrl", "a")
            ag.type(main_wid, text)
            ag.key(main_wid, "Return")
            time.sleep(0.4)

        with Step("Resolution X = 640", "pixel click/type"):
            FALLBACKS.append("numeric fields (grey text on grey, OCR misses value and some labels): pixel click + type")
            edit_number("Resolution X", 900, 133, "640")
        with Step("Resolution Y = 360", "pixel click/type"):
            edit_number("Resolution Y", 900, 152, "360")
        with Step("Output path = temp folder", "pixel click/type"):
            edit_number("Output path", 500, 506, str(outdir) + "/")
        with Step("check file format reads PNG", "cua_locate (OCR)"):
            png = ag.locate(main_wid, "PNG")
            log(f"     OCR sees 'PNG' at {png and (png['cx'], png['cy'])}  (default file format already PNG)")
            assert png, "file format PNG not visible"

        with Step("Render tab", "pixel click (icon only)"):
            ag.hover_click(main_wid, 16, 109)
            if not ag.locate(main_wid, "Render Engine"):
                ag.hover_click(main_wid, 16, 109)
            assert ag.locate(main_wid, "Render Engine"), "Render tab did not open"

        with Step("Render Engine -> Workbench", "cua_locate (OCR) + pixel click"):
            for _ in range(3):
                ag.hover_click(main_wid, 900, 106)
                if ag.locate(main_wid, "Workbench"):
                    break
            item = ag.locate(main_wid, "Workbench")
            assert item, "engine dropdown did not open / Workbench not visible"
            ox, oy = ag.read(main_wid)
            ag.hover_click(main_wid, item["cx"] + ox, item["cy"] + oy)
            time.sleep(0.5)
            shown = ag.locate(main_wid, "Workbench")
            assert shown and shown["cy"] < 130, f"engine not switched: {shown}"
            log("     OCR confirms the Render Engine field now reads Workbench")

        def menu_item(wid: int, menu_xy, goal: str, pixel_xy, appears, what: str):
            """Open a menu (pixel), then let cua_act click the item by its OCR label; fall back to a pixel click."""
            sx, sy = menu_xy
            ag.hover_click(wid, sx, sy)
            st = ag.probe_act(wid, goal)
            try:
                return ag.wait_window(appears, 8 if st == "completed" else 1)
            except TimeoutError:
                log(f"     cua_act did not trigger '{what}' (status {st}); using a pixel click")
                FALLBACKS.append(f"menu item '{what}': pixel click")
                if not ag.wait_text(wid, what.split()[-1], 2):  # menu may have been closed by the probe
                    ag.hover_click(wid, sx, sy)
                ag.hover_click(wid, *pixel_xy)
                return ag.wait_window(appears, 40)

        with Step("Render > Render Image", "pixel click (menu) + cua_act item"):
            before = {w["window_id"] for w in ag.windows()}
            rw = menu_item(main_wid, (121, 14), 'Click the menu item "Render Image"', (164, 37),
                           lambda w: w["window_id"] not in before and "Render" in w["title"], "Render Image")
            render_wid = rw["window_id"]
            wf = ag.call("cua_wait_for", pid=ag.pid, window_id=render_wid, text_appears="Time:", use_ocr="always", timeout_ms=40000)
            log(f"     cua_wait_for 'Time:' -> {wf.get('status')} after {wf.get('waited_ms')} ms")
            log("     render window up, header shows the finished render stats")
            time.sleep(0.8)

        with Step("Image > Save As...", "pixel click (menu) + cua_act item"):
            before = {w["window_id"] for w in ag.windows()}
            fb = menu_item(render_wid, (183, 14), 'Click the menu item "Save As..."', (217, 198),
                           lambda w: w["window_id"] not in before, "Save As")
            fb_wid = fb["window_id"]
            time.sleep(0.8)

        with Step("file browser: folder + file name", "pixel click/type"):
            fx, fy = fb["x"], fb["y"]
            ag.hover(fx + 530, fy + 340)  # over the file list: T hides the bookmarks/volumes sidebar
            ag.key(fb_wid, "t")
            time.sleep(0.4)
            ag.hover_click(fb_wid, fx + 550, fy + 21)  # directory field
            ag.hotkey(fb_wid, "ctrl", "a")
            ag.type(fb_wid, str(outdir) + "/")
            ag.key(fb_wid, "Return")
            time.sleep(0.5)
            ag.hover_click(fb_wid, fx + 490, fy + 579)  # file name field
            ag.hotkey(fb_wid, "ctrl", "a")
            ag.type(fb_wid, "render.png")
            ag.key(fb_wid, "Return")
            time.sleep(0.5)
            st = ag.probe_act(fb_wid, 'Click the "Save As Image" button')
            end = time.time() + 4
            while time.time() < end and not (outdir / "render.png").exists():
                time.sleep(0.3)
            if not (outdir / "render.png").exists():
                log(f"     cua_act did not press Save As Image (status {st}); using a pixel click")
                FALLBACKS.append("'Save As Image' button: pixel click")
                ag.hover_click(fb_wid, fx + 987, fy + 579)
                end = time.time() + 15
                while time.time() < end and not (outdir / "render.png").exists():
                    time.sleep(0.3)

        with Step("tool-side check of the result window", "cua_verify"):
            try:
                v = ag.call("cua_verify", pid=ag.pid, window_id=render_wid,
                            condition='The Render Result image shows a grey cube')
                log(f"     cua_verify -> verified={v.get('verified')} (informational only)")
            except Exception as e:  # informational
                log(f"     cua_verify failed: {e}")

        # ---------------------------------------------------------------- ground truth
        with Step("ground truth: PNG on disk", "stdlib PNG decoder"):
            f = outdir / "render.png"
            ag.call("cua_wait_for", file_stable=str(f), stable_ms=800, timeout_ms=10000)
            assert f.exists(), f"no PNG at {f}"
            info = png_info(f)
            log(f"     {f.name}: {info}")
            assert (info["width"], info["height"]) == (640, 360), f"wrong size {info['width']}x{info['height']}"
            assert info.get("distinct_colors", 2) > 8, f"flat image: {info.get('distinct_colors')} colours"
            ok = True

        # informational only, after the result is safe: can cua_act edit a Blender number field?
        try:
            ag.probe_act(main_wid, 'Click the "Resolution X" field, type 800 and press Enter')
        except Exception as e:
            log(f"     probe failed: {e}")
    except Exception as e:
        log(f"FAILED: {type(e).__name__}: {e}")
    finally:
        if rec:
            time.sleep(1.0)
            rec.stop()
        if not a.keep:
            try:
                ag.call("cua_sandbox_destroy", name=a.name)
            except Exception:
                pass
            shutil.rmtree(tmp, ignore_errors=True)
        else:
            log(f"--keep: sandbox '{a.name}' and {tmp} left in place")
        ag.c.close()

    print("\n--- summary " + "-" * 60)
    for n, dt, route in TIMINGS:
        print(f"{dt:6.1f}s  {n:45s} {route}")
    print(f"total {time.perf_counter() - T0:.1f}s")
    print("cua_act probes (status as reported by the tool, never used for pass/fail):")
    for p in ACT_PROBES:
        print(f"   {p['status']:18s} {p['ms']}ms  {p['goal']}")
    print("native fallbacks:")
    for fb_ in dict.fromkeys(FALLBACKS):
        print("   -", fb_)
    print("RESULT:", "PASS" if ok else "FAIL")
    print("EXAMPLE_RESULT " + json.dumps({"pass": bool(ok), "seconds": round(time.perf_counter() - T0, 1),
          "native_fallback_steps": ag.native_inputs, "cua_act_calls": len(ACT_PROBES)}), flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
