#!/usr/bin/env python3
"""
Live input check on a real browser. The page logs the events it receives, so the browser is the judge, not our code.
Also checks that the user's own desktop saw nothing. About 20 s. Set AGENT_DESK_SCREEN to sway or hyprland to choose.
"""

from __future__ import annotations

import http.server
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from engine.desk import Desk

PAGE = """<!doctype html><meta charset=utf-8><title>probe</title><style>body{font:16px sans-serif;margin:20px;height:3000px}#c{width:400px;height:150px;background:#ddf;user-select:none}</style>
<button id=b>Press me</button> <select id=s><option>Apple<option>Banana<option>Cherry</select> <input id=i placeholder="Your name"> <input type=file id=f>
<div id=c>Canvas area</div><p id=late></p><script>
const L=(k,v)=>fetch('/log',{method:'POST',body:JSON.stringify([k,v])});
b.onclick=e=>{L('click',e.ctrlKey?'ctrl':'plain');setTimeout(()=>{late.innerHTML='<button onclick="L(\\'late\\',1)">Appears later</button>'},900)};
s.onchange=()=>L('select',s.value);i.onchange=()=>L('text',i.value);c.ondblclick=()=>L('dbl',1);c.oncontextmenu=e=>{e.preventDefault();L('right',1)};
let p=null;c.onpointerdown=e=>{p=[e.clientX,e.clientY,0]};c.onpointermove=e=>{if(p)p[2]++};onpointerup=e=>{if(p&&p[2]>3)L('drag',[Math.round(e.clientX-p[0]),Math.round(e.clientY-p[1]),p[2]]);p=null};
onscroll=()=>{clearTimeout(window.t);t=setTimeout(()=>L('scroll',scrollY),150)};onkeydown=e=>{if(e.key==='F2'||(e.ctrlKey&&e.altKey))L('key',(e.ctrlKey?'ctrl+':'')+(e.altKey?'alt+':'')+e.key)};f.onchange=()=>L('file',f.files[0].name)</script>"""


def host() -> dict:
    try:
        cl = json.loads(subprocess.run(["hyprctl", "clients", "-j"], capture_output=True, text=True, timeout=5).stdout)
        return {"windows": {c["address"]: f"{c['class']}|{c['title'][:40]}|{c['workspace']['name']}" for c in cl}, "active": json.loads(subprocess.run(["hyprctl", "activewindow", "-j"], capture_output=True, text=True, timeout=5).stdout).get("address")}
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}


def main() -> int:
    log: list = []

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            b = PAGE.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def do_POST(self):
            log.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(204)
            self.end_headers()

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    before = host()
    d = Desk(f"live-check-{os.getpid() % 0xFFFF:x}")
    up = d.rt / "home" / "hello.txt"
    up.write_text("hi")
    try:
        d.launch(f"http://127.0.0.1:{srv.server_address[1]}/")
        t0 = time.monotonic()
        r = [
            d.do([{"click": "Press me"}, {"click": "Appears later"}, {"click": "Press me", "mods": ["ctrl"]}]),
            d.do([{"click": "Apple"}, {"click": "Cherry"}]),
            d.do([{"type": "Zoë ✓ 100% {ok}", "at": "Your name"}, {"key": "Tab"}]),
            d.do([{"click": "Canvas area", "count": 2}, {"click": "Canvas area", "button": "right"}, {"key": "F2"}, {"key": "ctrl+alt+k"}]),
        ]
        x, y, _ = d.locate("Canvas area", {}, 3)
        r.append(d.do([{"drag": [[x, y + 40], [x + 200, y + 90]]}, {"click": "Choose File"}, {"wait": "Cancel", "timeout": 20}]))
        r.append(d.do([{"type": str(up)}, {"click": "Open"}, {"wait_gone": "Cancel"}, {"wait": "hello.txt"}, {"scroll": [600, 600], "dy": 5}, {"wait": 600}]))
        secs = time.monotonic() - t0
        from engine import desk_view

        v = desk_view.attach(d.name)
        clean = d.look().array()[..., :3].copy()
        seen = [desk_view.picture(v).tobytes() != d.look().data for _ in range(3)]
        time.sleep(0.4)
        spoiled = int((abs(d.look().array()[..., :3].astype(int) - clean) > 24).sum())
        v.close()
        r.append(d.do([{"click": "Text that does not exist", "timeout": 0.5}, {"key": "F2"}]))
        time.sleep(0.4)
        after = host()
    finally:
        (Path("/tmp") / "desk-live-last.png").write_bytes(d.png()[0]) if "--shot" in sys.argv else None
        kind = d.screen.kind
        d.close()
    got: dict = {}
    for k, v in log:
        got.setdefault(k, []).append(v)
    drag = (got.get("drag") or [[0, 0, 0]])[-1]
    checks = {
        "click": got.get("click") == ["plain", "ctrl"],
        "text that appears later": got.get("late") == [1],
        "native dropdown list": got.get("select") == ["Cherry"],
        "unicode typing": got.get("text") == ["Zoë ✓ 100% {ok}"],
        "double click": got.get("dbl") == [1],
        "right click": got.get("right") == [1],
        "keys": got.get("key") == ["F2", "ctrl+alt+k"],
        "drag": abs(drag[0] - 200) <= 2 and abs(drag[1] - 50) <= 2,
        "native file dialog": got.get("file") == ["hello.txt"],
        "scroll": (got.get("scroll") or [0])[-1] > 100,
        "watching shows the pointer, the agent's view stays clean": all(seen) and spoiled < 60,
        "missing target stops the batch": r[-1]["ok"] is False and r[-1]["done"] == 0,
    }
    if before and after:
        ours = {a: w for a, w in after["windows"].items() if a not in before["windows"] and ("probe" in w or kind == "sway" and "ive-check" in w)}
        checks["nothing appeared on your desktop"] = not ours
    for k, ok in checks.items():
        print(f"  {'ok  ' if ok else 'FAIL'} {k}")
    print(f"{kind}: {sum(checks.values())}/{len(checks)} in {secs:.1f}s of actions")
    if not all(checks.values()):
        print("events:", got)
        for x in r:
            print(x["error"] or x["notes"])
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
