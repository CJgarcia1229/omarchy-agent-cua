"""Watch or record desks while agents work on them. Read-only: nothing here can send input."""

from __future__ import annotations

import contextlib
import http.server
import io
import json
import secrets
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from .screens import desks, find_desk
from .wl import WaylandDesk, WaylandError


def attach(name: str) -> WaylandDesk:
    m = find_desk(name)
    if not m:
        raise RuntimeError(f"No open desk named {name!r}. Open: {', '.join(d['name'] for d in desks()) or 'none'}")
    return WaylandDesk(Path(m["runtime_dir"]) / m["wayland_display"], allowed_root=m["runtime_dir"], ns=m["ns"], input=False)


def record(name: str, out: str, seconds: float | None = None, fps: int = 15) -> None:
    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg is needed for recording")
    d = attach(name)
    f = d.capture(cursor=True)
    # Frames are stamped when they arrive, so a busy machine gives fewer pictures but never a wrong clock.
    p = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-y", "-use_wallclock_as_timestamps", "1", "-f", "rawvideo", "-pix_fmt", "bgr0", "-s", f"{f.w}x{f.h}", "-framerate", str(fps), "-i", "-", "-fps_mode", "vfr", "-pix_fmt", "yuv420p", "-crf", "20", "-preset", "veryfast", "-movflags", "+faststart", out],
        stdin=subprocess.PIPE,
    )
    Path(out + ".json").write_text(json.dumps({"started": time.time()}))
    try:
        _changes(lambda: d.capture(cursor=True).data, p.stdin.write, seconds, fps)
    except (WaylandError, OSError, KeyboardInterrupt):
        pass  # the desk closed or the user stopped: keep what we have
    with contextlib.suppress(OSError):
        p.stdin.close()
    p.wait()
    d.close()


def _changes(capture: Any, write: Any, seconds: float | None, fps: int) -> None:
    """Write a picture whenever it changed, and once a second regardless. Always a fresh one, however slow `write` is."""
    t0 = time.monotonic()
    last, sent = None, 0.0
    try:
        while seconds is None or time.monotonic() - t0 < seconds:
            t = time.monotonic()
            now = capture()
            if now != last or t - sent >= 1:
                write(now)
                last, sent = now, t
            time.sleep(max(0.0, t + 1 / fps - time.monotonic()))
    finally:
        if last is not None:
            with contextlib.suppress(OSError):
                write(last)  # the end of the video is now, not the last change


_PAGE = """<!doctype html><meta charset=utf-8><title>Agent desks</title><style>
body{{margin:0;background:#111;color:#ddd;font:14px system-ui;padding:16px}}main{{display:grid;gap:16px;grid-template-columns:repeat(auto-fit,minmax(min(100%,560px),1fr))}}
figure{{margin:0}}img{{width:100%;display:block;border-radius:6px}}figcaption{{padding:6px 2px}}</style><main id=m></main><script>
let shown='';async function f(){{try{{const n=await(await fetch('{k}/desks')).json();if(n.join()!==shown){{shown=n.join();m.replaceChildren(...n.map(x=>{{const g=document.createElement('figure'),i=new Image,c=document.createElement('figcaption');i.src='{k}/live/'+x;i.alt='Live view of '+x;c.textContent=x;g.append(i,c);return g}}));if(!n.length)m.textContent='No desk is open. This page updates by itself.'}}}}catch{{}}}}f();setInterval(f,1500)</script>"""


def serve(port: int = 0, fps: float = 8) -> tuple[http.server.ThreadingHTTPServer, str]:
    key = "/" + secrets.token_urlsafe(16)  # other users of this machine can reach localhost too

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_a: Any) -> None:
            pass

        def _send(self, body: bytes, kind: str) -> None:
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if self.path == key:
                return self._send(_PAGE.format(k=key).encode(), "text/html; charset=utf-8")
            if self.path == key + "/desks":
                return self._send(json.dumps([d["name"] for d in desks()]).encode(), "application/json")
            if self.path.startswith(key + "/live/"):
                return self._live(self.path.rsplit("/", 1)[1])
            self.send_error(404)

        def _live(self, name: str) -> None:
            try:
                d = attach(name)
            except (RuntimeError, OSError):
                return self.send_error(404)
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=f")
            self.end_headers()
            last, sent = b"", 0.0
            try:
                self.wfile.write(b"--f\r\n")
                while True:
                    f = d.capture(cursor=True)
                    # A still picture is sent again now and then, which is also how a closed tab is noticed.
                    if f.data != last or time.monotonic() - sent > 5:
                        last, sent = f.data, time.monotonic()
                        b = io.BytesIO()
                        f.image().save(b, "JPEG", quality=82)
                        # Browsers draw a picture once the boundary after it arrives, so it goes out right away.
                        self.wfile.write(b"Content-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % b.tell() + b.getvalue() + b"\r\n--f\r\n")
                    time.sleep(1 / fps)
            except (WaylandError, OSError):
                pass
            finally:
                d.close()

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}{key}"
