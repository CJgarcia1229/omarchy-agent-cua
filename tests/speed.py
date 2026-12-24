#!/usr/bin/env python3
"""
How fast are the hands? The four jobs of tests/agent/tasks.py as fixed scripts, without a model: open the app, run every
step, check the result the same way. What is left is the app's own time plus whatever the desk wastes.

  tests/speed.py [freecad blender audacity webqa] [--runs 3] [--jobs 1]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE / "agent")]
from engine.desk import Desk  # noqa: E402
from tasks import TASKS  # noqa: E402

SCRIPTS = {
    "freecad": ("freecad", [
        {"click": "Done"}, {"key": "ctrl+n"}, {"click": [370, 38]}, {"click": "Part"}, {"click": [231, 116]}, {"click": [1090, 412]}, {"click": "Box", "near": [990, 430]},
        {"type": "40", "at": [1165, 471], "clear": True}, {"type": "20", "at": [1165, 502], "clear": True}, {"type": "10", "at": [1165, 533], "clear": True}, {"click": "Create"},
        {"click": [1090, 412]}, {"click": "Cylinder", "near": [990, 430]}, {"scroll": [1090, 600], "dy": 10},
        {"type": "20", "at": [1165, 430], "clear": True}, {"type": "10", "at": [1165, 461], "clear": True}, {"type": "-50", "at": [1165, 492], "clear": True}, {"scroll": [1090, 500], "dy": -20},
        {"type": "3", "at": [1165, 471], "clear": True}, {"type": "110", "at": [1165, 502], "clear": True}, {"click": "Create"}, {"click": "Close"},
        {"click": "Box", "near": [80, 179]}, {"click": "Cylinder", "near": [90, 197], "mods": ["ctrl"]}, {"click": [996, 116]}, {"click": "Cut", "near": [70, 180]},
        {"key": "ctrl+e"}, {"click": [620, 582]}, {"click": "STL Mesh"}, {"type": "{out}/bracket.stl", "at": [620, 552], "clear": True}, {"click": "Save"}, {"wait_file": "{out}/bracket.stl"},
    ]),
    "audacity": ("audacity", [
        {"click": "Continue"}, {"click": "OK"}, {"click": "Generate"}, {"click": "Tone..."}, {"click": [690, 465]}, {"type": "03"},
        {"click": "Generate", "near": [740, 502]}, {"wait_gone": "Tone"}, {"key": "ctrl+shift+e"}, {"wait": "Export Audio"},
        {"type": "tone.wav", "at": [628, 174], "clear": True}, {"type": "{out}", "at": [628, 218], "clear": True}, {"key": "Tab"},
        {"click": "Export", "near": [882, 628]}, {"wait_file": "{out}/tone.wav"},
    ]),
    "webqa": ("{url}", [
        {"click": "Sign up"}, {"wait": "Confirm password"}, {"type": "smoketester", "at": [640, 292]}, {"type": "smoke@shop.example", "at": [640, 393]},
        {"type": "Sm0ke-Test-Pass!", "at": [640, 494]}, {"type": "Sm0ke-Test-Pass!", "at": [640, 595]}, {"click": "Create account", "near": [399, 676]},
        {"click": "Go to settings"}, {"wait": "Save settings"}, {"click": [944, 309]}, {"click": [944, 360]}, {"click": [944, 411]}, {"click": [640, 496]}, {"key": "Down"}, {"key": "Return"},
        {"click": "Save settings"}, {"wait": "Settings saved"}, {"key": "F5"}, {"wait_gone": "Settings saved"}, {"click": "My list"}, {"wait": "New item"},
        {"type": "Smoke test item", "at": [640, 292]}, {"click": "Add item"}, {"wait": "Smoke test item"}, {"click": [926, 458]}, {"wait_gone": "Smoke test item"},
    ]),
    "blender": ("blender", [
        {"click": [639, 598]}, {"key": "Escape"}, {"click": [1068, 277]}, {"click": [1213, 273], "count": 2}, {"key": "ctrl+a"}, {"type": "640\t360\n"},
        {"move": [600, 500]}, {"key": "F12"}, {"wait": "Blender Render"}, {"wait": 8000}, {"move": [960, 420]}, {"key": "alt+s"}, {"wait": "Blender File View"},
        {"click": [662, 121]}, {"key": "ctrl+a"}, {"type": "{out}/\n"}, {"click": [600, 679], "count": 2}, {"key": "ctrl+a"}, {"type": "frame.png\n"},
        {"click": [1096, 679]}, {"wait_file": "{out}/frame.png"},
    ]),
}


def run(name: str) -> dict:
    app, steps = SCRIPTS[name]
    out = Path(tempfile.mkdtemp(prefix=f"speed-{name}-"))
    web, url = None, ""
    if TASKS[name].get("server"):
        web = subprocess.Popen([sys.executable, "-u", str(HERE.parent / TASKS[name]["server"] / "server.py"), "0"], stdout=subprocess.PIPE, text=True, cwd=out)
        url = re.search(r"http://\S+", web.stdout.readline() or "").group(0)
    fill = lambda s: s.replace("{out}", str(out)).replace("{url}", url)  # noqa: E731
    steps = json.loads(fill(json.dumps(steps)))
    t0 = time.monotonic()
    d = Desk(f"speed-{name}-{os.getpid() % 997}")
    try:
        r = d.launch(fill(app))
        t1 = time.monotonic()
        res = d.do(steps)
        t2 = time.monotonic()
        if name == "webqa":
            seen = " ".join(ln["t"] for ln in d.text())
            ok, why = res["ok"] and "Write release notes" in seen, seen[:120]
        else:
            try:
                ok, why = TASKS[name]["check"](out, "")
            except Exception as exc:
                ok, why = False, f"{type(exc).__name__}: {exc}"
        if not (ok and res["ok"]):
            (out / "end.png").write_bytes(d.png()[0])
            why = f"{res['error']} | {why} | {out}/end.png"
        return {"task": name, "pass": bool(ok and res["ok"]), "open_s": round(t1 - t0, 2), "appeared_s": r["appeared_s"], "steps_s": round(t2 - t1, 2), "steps": len(steps), "total_s": round(t2 - t0, 2), "took": " ".join(f"{next(iter(s))}:{t * 1000:.0f}" for s, t in zip(steps, res.get("took", []))), "check": why}
    finally:
        d.close()
        if web:
            web.kill()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("tasks", nargs="*", default=sorted(SCRIPTS))
    ap.add_argument("--runs", type=int, default=1)
    ap.add_argument("--out", type=Path)
    a = ap.parse_args()
    rows = []
    for name in a.tasks:
        rs = []
        for _ in range(a.runs):
            r = {**run(name), "load": round(os.getloadavg()[0], 1)}
            rs.append(r)
            print(json.dumps(r), flush=True)
        rows += rs
        if a.runs > 1:
            print(f"   {name}: {sum(r['pass'] for r in rs)}/{len(rs)} passed, median open {statistics.median(r['open_s'] for r in rs):.2f}s, steps {statistics.median(r['steps_s'] for r in rs):.2f}s")
    if a.out:
        a.out.write_text(json.dumps(rows, indent=1) + "\n")


if __name__ == "__main__":
    main()
