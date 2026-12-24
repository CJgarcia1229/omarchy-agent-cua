#!/usr/bin/env python3
"""
How fast are the eyes? A button jumps to a random place each time it is hit. Chrome, not our code, keeps the time: from
the moment the page moves the button to the moment the click arrives. No model takes part: this is the time to find a
known target and click it, the part of every step that a model's thinking comes on top of.

  tests/reflex.py [--hits 100] [--out file.json] [--record file.mp4]
"""

from __future__ import annotations

import argparse
import http.server
import json
import os
import statistics
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from engine.desk import Desk  # noqa: E402

PAGE = """<!doctype html><meta charset=utf-8><title>reflex</title><style>body{margin:0;font:18px sans-serif;background:#f4f5f7;overflow:hidden}
#b{position:absolute;width:96px;height:40px;border:0;border-radius:8px;background:#2563eb;color:#fff;font:600 17px sans-serif}
.w{position:absolute;color:#667}#n{position:absolute;left:20px;top:660px}</style><div id=d></div><button id=b>Target</button><div id=n></div><script>
const N=%d,icon=%d,ms=[];let t=0,t0=0,miss=0,r=7;const R=()=>(r=(r*48271)%%2147483647)/2147483647;
if(icon)b.innerHTML='<svg width=22 height=22 viewBox="0 0 22 22"><path d="M11 1l3 7h7l-5 5 2 8-7-5-7 5 2-8-5-5h7z" fill="#fff"/></svg>';
'Alpha Beta Gamma Delta Epsilon Zeta Theta Kappa Lambda Sigma'.split(' ').forEach((w,i)=>d.innerHTML+=`<span class=w style="left:${40+i%%5*240}px;top:${60+(i/5|0)*560}px">${w}</span>`);
const go=()=>{if(ms.length==N){b.remove();n.textContent='Finished';fetch('/log',{method:'POST',body:JSON.stringify([ms,performance.now()-t0,miss])});return}
b.style.left=20+R()*1100+'px';b.style.top=100+R()*480+'px';t=performance.now()};
onpointerdown=e=>{if(!b.contains(e.target)){miss++;return}ms.push(performance.now()-t);if(ms.length==1)t0=performance.now();go()};b.style.left='500px';b.style.top='300px';t=performance.now()</script>"""


def run(hits: int, icon: bool, film: Path | None = None) -> dict:
    log: list = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = (PAGE % (hits, icon)).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            log.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(204)
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    d = Desk(f"reflex-{os.getpid() % 997}-{int(icon)}")
    try:
        d.launch(f"http://127.0.0.1:{srv.server_port}/")
        d.do([{"wait": "Lambda"}])
        if film:
            from engine.desk_view import record

            threading.Thread(target=record, args=(d.name, str(film)), kwargs={"fps": 30}).start()
            time.sleep(0.5)
        d.png()
        h = d.last.array().shape[0]
        # The page is below the browser's own bar, whose height is what is left over.
        top = next(int(ln["y"]) for ln in d.text() if ln["t"].strip().startswith("Alpha")) - 62
        target = {"like": [500, 300 + top, 96, 40]} if icon else "Target"
        r = d.do([{"repeat": [{"click": target}], "times": 2 * hits, "timeout": 120}])  # over when there is no target left
        for _ in range(50):
            if log:
                break
            time.sleep(0.05)
        ms, span, misses = log[0] if log else ([], 0, None)
        ms = sorted(ms[1:])  # the first one was already there, at rest
        ok = r["ok"] and len(ms) == hits - 1
        return {"target": "icon" if icon else "text", "pass": ok, "why": r["error"], "hits": hits, "misses": misses, "screen": [d.last.w, h], "clicks_per_minute": round((hits - 1) / span * 60_000) if span else None, "ms_median": round(statistics.median(ms)) if ms else None,
                "ms_p95": round(ms[int(len(ms) * 0.95)]) if ms else None, "load": round(os.getloadavg()[0], 1)}
    finally:
        d.close()
        srv.shutdown()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--hits", type=int, default=100)
    ap.add_argument("--out", type=Path)
    ap.add_argument("--record", type=Path, help="keep a video of the round with text")
    a = ap.parse_args()
    rows = [run(a.hits, icon, None if icon else a.record) for icon in (False, True)]
    for r in rows:
        print(json.dumps(r))
    if a.out:
        a.out.write_text(json.dumps(rows, indent=1) + "\n")
    return 0 if all(r["pass"] for r in rows) else 1


if __name__ == "__main__":
    sys.exit(main())
