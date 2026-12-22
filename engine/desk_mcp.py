"""Lean stdio MCP server: four tools over `engine.desk`. No cua-driver, no plugin, no decision model, no cloud."""

from __future__ import annotations

import base64
import json
import os
import queue
import signal
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path
from typing import Any

from . import sight
from .desk import Desk

VERSION = "2.0.0"

INSTRUCTIONS = """Desks are private background screens. Apps on a desk never touch the user's mouse, focus or windows, so use them freely.
Work like this: desk_open an app, look at the screenshot, then send MANY steps in one desk_do. Every call returns a fresh screenshot, so never call desk_see just to check.
Be bold with batches: a round trip costs seconds, a step costs milliseconds. Do not pad with waits: every step already waits for the screen to settle. Steps can click text that is not on screen yet (a menu item, a dialog button); it is waited for. The batch stops at the first step that fails and tells you where.
Prefer keyboard shortcuts and typing over hunting for icons. For icon buttons use [x,y] from the screenshot; its pixels are the desk's coordinates."""

_STEP_DOC = """Steps run in order; the screen is watched until it settles after each. Each step has ONE of these verbs:
{"click": T, "button"?: "right", "count"?: 2, "mods"?: ["ctrl"]}
{"type": "text", "at"?: T (click there first), "clear"?: true (replace content), "enter"?: true}
{"key": "ctrl+shift+s", "times"?: 3}
{"copy": "selection"|"all", "keys"?: "ctrl+shift+c" in terminals}  returns the exact text; use it instead of reading numbers off the image
{"scroll": [x,y], "dy": 5}  (+ is down, wheel notches; "dx" for sideways)
{"drag": [[x,y],[x,y]]}
{"move": T}  (hover)
{"wait": "text or window title"} until it appears (or ms, for something slow like a render)   {"wait_gone": "text"}   {"wait_file": "/path"}  (file fully written)
{"focus": "window title"}
T is [x,y] or visible text such as "Export...". Text is waited for up to "timeout" s (default 5). If text appears more than once add "near": [x,y] or "nth": 2.
In file dialogs type the full path, then click Open or Save (Enter is not always accepted).
Example: [{"key":"ctrl+shift+e"},{"type":"/tmp/out.png","at":"File name","clear":true},{"click":"Save"},{"wait_file":"/tmp/out.png"}]"""

TOOLS = [
    {
        "name": "desk_open",
        "description": "Open an app, command or URL on a private background desk and return a screenshot once it is ready. Creates the desk if needed. Open several apps on one desk, or use different desk names to work in parallel.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "app": {"type": "string", "description": "Command, app name or URL, e.g. \"freecad /tmp/a.step\", \"Audacity\", \"https://example.com\""},
                "desk": {"type": "string", "description": "Desk name (default \"main\")"},
                "profile": {"type": "string", "enum": ["clean", "saved", "mine"], "description": "New desks only. clean: throwaway home folder (default). saved: private home kept for next time, e.g. to stay logged in. mine: the user's real app settings; only if asked."},
                "size": {"type": "array", "items": {"type": "integer"}, "description": "New desks only: [width, height], default [1280, 800]"},
            },
            "required": ["app"],
        },
    },
    {
        "name": "desk_do",
        "description": "Run a batch of mouse and keyboard steps on a desk, then return a screenshot. " + _STEP_DOC,
        "inputSchema": {
            "type": "object",
            "properties": {
                "steps": {"type": "array", "items": {"type": "object"}, "description": "1 to 60 steps"},
                "desk": {"type": "string"},
                "screenshot": {"type": "boolean", "description": "false to skip the image on success (default true)"},
            },
            "required": ["steps"],
        },
    },
    {
        "name": "desk_see",
        "description": "Look at a desk without acting. region [x,y,w,h] returns that part enlarged, for small text or icons. text:true returns the visible text with coordinates instead of an image; ~ marks an uncertain read.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "desk": {"type": "string"},
                "region": {"type": "array", "items": {"type": "integer"}},
                "text": {"type": "boolean"},
            },
        },
    },
    {
        "name": "desk_close",
        "description": "Close a desk and every app on it. Desks also close when this session ends.",
        "inputSchema": {"type": "object", "properties": {"desk": {"type": "string"}}},
    },
]


class Server:
    def __init__(self) -> None:
        self.desks: dict[str, Desk] = {}
        self.lock = threading.Lock()
        self.locks: dict[str, threading.Lock] = {}
        self.out: queue.SimpleQueue[str | None] = queue.SimpleQueue()
        self.writer = threading.Thread(target=self._write, name="replies", daemon=True)
        self.writer.start()
        self.pool = ThreadPoolExecutor(16, thread_name_prefix="call")
        self.running: set[Any] = set()
        self.closed = False

    def _named_lock(self, name: str) -> threading.Lock:
        with self.lock:
            return self.locks.setdefault(name, threading.Lock())

    def _desk(self, name: str) -> Desk:
        d = self.desks.get(name)
        if not d:
            have = ", ".join(sorted(self.desks)) or "none"
            raise RuntimeError(f"No desk named \"{name}\" is open (open desks: {have}). Start one with desk_open.")
        return d

    @staticmethod
    def _record(d: Desk) -> None:
        """AGENT_DESK_RECORD=/some/folder keeps a video of every desk."""
        from .desk_view import record

        out = Path(os.environ["AGENT_DESK_RECORD"])
        out.mkdir(parents=True, exist_ok=True)
        threading.Thread(target=lambda: _quiet(lambda: record(d.name, str(out / f"{d.name}.mp4"))), name="record").start()

    @staticmethod
    def _img(d: Desk, region: list[int] | None = None) -> dict[str, Any]:
        data, mime = d.png(region=region)
        return {"type": "image", "data": base64.b64encode(data).decode(), "mimeType": mime}

    def call(self, name: str, a: dict[str, Any]) -> dict[str, Any]:
        desk = str(a.get("desk") or "main")
        with self._named_lock(desk):
            if name == "desk_open":
                d = self.desks.get(desk)
                fresh = d is None
                if d is None:
                    w, h = (a.get("size") or [1280, 800])[:2]
                    # Unique on disk, short in chat: two agent sessions may both call their desk "main".
                    d = Desk(f"{desk[:14]}-{os.getpid() % 0xFFFF:x}", width=w, height=h, profile=a.get("profile") or "clean") if (a.get("profile") != "saved") else Desk(desk, width=w, height=h, profile="saved")
                    with self.lock:
                        if not self.closed:
                            self.desks[desk] = d
                    if self.closed:
                        d.close()
                        raise RuntimeError("the session is ending")
                    if os.environ.get("AGENT_DESK_RECORD"):
                        self._record(d)
                try:
                    r = d.launch(str(a.get("app") or ""))
                except Exception:
                    if fresh:
                        self.desks.pop(desk, None)
                        d.close()
                    raise
                d.read_ahead()
                w, h = d.wl.size
                return self._ok(f"\"{r['window']}\" is open on desk \"{desk}\" ({w}x{h}), ready in {r['ready_s']}s. Windows: {'; '.join(d.windows())}" + (" The window is still empty; look again in a moment." if r["blank"] else ""), self._img(d))
            if name == "desk_do":
                d = self._desk(desk)
                r = d.do(a.get("steps"))
                bits = [f"{r['done']}/{r['total']} steps done in {r['seconds']}s." if r["ok"] else f"{r['error']}\nSteps 1-{r['done']} did run." if r["done"] else str(r["error"])]
                if r["notes"]:
                    bits.append("; ".join(r["notes"]))
                if r["opened"]:
                    bits.append("New window: " + "; ".join(r["opened"]))
                if r["closed"]:
                    bits.append("Closed: " + "; ".join(r["closed"]))
                if not r["changed"]:
                    bits.append("Nothing on screen changed.")
                if r["working"]:
                    bits.append("The app is still busy; add a {\"wait\": ...} step for the result.")
                elif r["still_moving"]:
                    bits.append("The screen is still changing.")
                skip = r["ok"] and a.get("screenshot") is False
                return self._ok("\n".join(bits), *([] if skip else [self._img(d)]), err=not r["ok"])
            if name == "desk_see":
                d = self._desk(desk)
                with d.lock:
                    region = a.get("region")
                    if a.get("text"):
                        return self._ok("\n".join(f"[{ln['x'] + ln['w'] / 2:.0f},{ln['y'] + ln['h'] / 2:.0f}] {'~' if min(w['c'] for w in ln['words']) < 45 else ''}{ln['t']}" for ln in d.text(region)) or "No readable text.")
                    d.look()
                    return self._ok("Windows: " + ("; ".join(d.windows()) or "none"), self._img(d, region))
            if name == "desk_close":
                with self.lock:
                    d = self.desks.pop(desk, None)
                if d:
                    d.close()
                return self._ok(f"Desk \"{desk}\" closed." if d else f"Desk \"{desk}\" was not open.")
        raise ValueError(f"unknown tool {name}")

    @staticmethod
    def _ok(text: str, *extra: dict[str, Any], err: bool = False) -> dict[str, Any]:
        return {"content": [{"type": "text", "text": text}, *extra], "isError": err}

    def send(self, obj: dict[str, Any]) -> None:
        self.out.put(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))

    def _write(self) -> None:
        """A thread of its own, so that a client that is slow to read never keeps us from hearing it hang up."""
        while (line := self.out.get()) is not None:
            try:
                sys.stdout.write(line + "\n")
                sys.stdout.flush()
            except (OSError, ValueError):
                return  # the client is gone; end of input follows and shuts everything down

    def handle(self, req: dict[str, Any]) -> None:
        rid, method = req.get("id"), req.get("method")
        if method == "initialize":
            sight.warm()
            pv = (req.get("params") or {}).get("protocolVersion") or "2025-06-18"
            self.send({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": pv, "capabilities": {"tools": {}}, "serverInfo": {"name": "agent-desk", "version": VERSION}, "instructions": INSTRUCTIONS}})
        elif method == "tools/list":
            self.send({"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            p = req.get("params") or {}
            if p.get("name") == "desk_close" and (d := self.desks.get(str((p.get("arguments") or {}).get("desk") or "main"))):
                d.cancel()  # here and not in a worker: they may all be waiting behind the batch this must stop
            if not self.closed:
                f = self.pool.submit(self._call, rid, req.get("params") or {})
                self.running.add(f)
                f.add_done_callback(self.running.discard)
        elif method == "ping":
            self.send({"jsonrpc": "2.0", "id": rid, "result": {}})
        elif rid is not None:
            self.send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"unknown method {method}"}})

    def _call(self, rid: Any, p: dict[str, Any]) -> None:
        try:
            res = self.call(str(p.get("name")), p.get("arguments") or {})
        except Exception as exc:
            if os.environ.get("AGENT_DESK_DEBUG"):
                traceback.print_exc(file=sys.stderr)
            res = self._ok(f"{exc}", err=True)
        self.send({"jsonrpc": "2.0", "id": rid, "result": res})

    def shutdown(self) -> None:
        with self.lock:
            if self.closed:
                return
            self.closed = True
            desks = list(self.desks.values())
            self.desks.clear()
        self.pool.shutdown(wait=False, cancel_futures=True)
        ts = [threading.Thread(target=lambda d=d: _quiet(d.close)) for d in desks]
        for t in ts:
            t.start()
        end = time.monotonic() + 8
        for t in ts:
            t.join(max(0.0, end - time.monotonic()))


def _quiet(fn: Any) -> None:
    try:
        fn()
    except Exception:
        pass


def main() -> None:
    srv = Server()
    # Ending at once is enough: each desk's keeper notices this process is gone and closes the desk. The same holds
    # for SIGKILL, a crash, or a desk that was only half open.
    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(s, lambda *_: os._exit(0))
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            srv.send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
            continue
        srv.handle(req)
    # End of input: the client is gone, or has asked its last question. Whatever hangs, including a client that no
    # longer reads, this process ends within 12 seconds, and the keepers close whatever is left.
    limit = threading.Timer(12, lambda: os._exit(0))
    limit.daemon = True
    limit.start()
    wait(list(srv.running), timeout=2)  # let answers in progress finish
    srv.out.put(None)
    srv.writer.join(2)
    srv.shutdown()
    os._exit(0)


if __name__ == "__main__":
    main()
