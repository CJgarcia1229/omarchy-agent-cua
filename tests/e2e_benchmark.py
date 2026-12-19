#!/usr/bin/env python3
"""
Reproducible live isolated E2E benchmark suite for omarchy-agent-cua.

Runs completely on silent Tier-1 named workspaces (`name:cua-*`) and Tier-2
GPU-accelerated nested Hyprland sandboxes (`name:cua-sb-*`). Never touches
the user's cursor, keyboard focus, active window, or workspace layout.

Scenarios:
  - gtk4       : Tier-1 GTK4 4-step flow (tab switch + checkbox OCR + text entry + export)
  - dark_ocr   : Tier-1 zero-AT-SPI dark canvas with colored button (2-pass OCR)
  - qt6        : Tier-2 Qt6 GPU nested sandbox (full keyboard typing + Apply)
  - chrome     : Tier-2 Google Chrome 6-step local test page form (cua_launch_browser + cua_act)
  - concurrent3: 3 concurrent agents (2x Tier-1 GTK4 + 1x Tier-2 Qt6)
  - concurrent4..6: Optional scaling stress tests (2x Tier-1 GTK4 + (N-2)x Tier-2 Qt6)
  - neg_validation: Tier-1 GTK4 form whose submit shows a validation error; the app records the rejected attempt and cua_act must report error_indicated
  - relayout   : Tier-1 GTK4 form where a toggle reveals fields and shifts the layout; the right fields must be filled

Every run also asserts that cua_act's own reported status agrees with ground truth (a `completed` with wrong
ground truth is a FAIL even if a later verify would pass).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import http.server
import json
import os
import socketserver
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

MCP_BIN = str(REPO_ROOT / "bin/omarchy-cua-mcp")


def hypr_snapshot() -> dict[str, Any]:
    w = json.loads(subprocess.check_output(["hyprctl", "-j", "activewindow"], text=True))
    mons = json.loads(subprocess.check_output(["hyprctl", "-j", "monitors"], text=True))
    cpos = subprocess.check_output(["hyprctl", "cursorpos"], text=True).strip()
    return {
        "activewindow_address": w.get("address"),
        "activewindow_workspace_id": (w.get("workspace") or {}).get("id"),
        "activewindow_workspace_name": (w.get("workspace") or {}).get("name"),
        "monitors_active_ws": {
            m.get("name"): (m.get("activeWorkspace") or {}).get("name")
            for m in mons
        },
        "cursorpos": cpos,
    }


class McpClient:
    def __init__(self, extra_env: dict[str, str] | None = None):
        env = os.environ.copy()
        if extra_env:
            env.update(extra_env)
        self.proc = subprocess.Popen(
            [MCP_BIN],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
            env=env,
        )
        self._id = 1
        self.rpc(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "e2e-bench", "version": "2.0"},
            },
        )
        assert self.proc.stdin is not None
        self.proc.stdin.write(
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}) + "\n"
        )
        self.proc.stdin.flush()

    def rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        rid = self._id
        self._id += 1
        assert self.proc.stdin is not None and self.proc.stdout is not None
        self.proc.stdin.write(
            json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}) + "\n"
        )
        self.proc.stdin.flush()
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise EOFError("MCP exited")
            msg = json.loads(line)
            if msg.get("id") == rid:
                return msg

    def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        resp = self.rpc("tools/call", {"name": name, "arguments": arguments})
        if "error" in resp:
            raise RuntimeError(f"MCP error on {name}: {resp['error']}")
        return resp["result"]

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.wait(timeout=3)
        except Exception:
            self.proc.kill()


GTK4_STUDIO_APP = r'''
import gi, os, sys
from pathlib import Path
gi.require_version("Gtk", "4.0")
from gi.repository import Gtk

RESULT_FILE = Path(sys.argv[1]) if len(sys.argv) > 1 else None

class StudioWin(Gtk.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Agent Studio Benchmark")
        self.set_default_size(640, 440)
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin_top=14, margin_bottom=14, margin_start=14, margin_end=14)
        self.set_child(root)

        nb = Gtk.Notebook()
        root.append(nb)

        gbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
        gbox.append(Gtk.Label(label="Workspace Overview: Idle"))
        gbox.append(Gtk.Button(label="Reset Workspace"))
        nb.append_page(gbox, Gtk.Label(label="General"))

        ebox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
        self.chk = Gtk.CheckButton(label="Include Metadata")
        self.entry = Gtk.Entry()
        self.entry.set_placeholder_text("Output Name")
        self.btn = Gtk.Button(label="Run Export")
        self.status = Gtk.Label(label="Status: Ready to export")
        self.btn.connect("clicked", self.on_export)
        for w in (self.chk, self.entry, self.btn, self.status):
            ebox.append(w)
        nb.append_page(ebox, Gtk.Label(label="Export"))

    def on_export(self, _btn):
        meta = "with-meta" if self.chk.get_active() else "no-meta"
        val = self.entry.get_text().strip() or "unnamed"
        txt = f"Status: Exported {val} ({meta})"
        self.status.set_text(txt)
        if RESULT_FILE:
            RESULT_FILE.write_text(txt, encoding="utf-8")

app = Gtk.Application(application_id=f"io.bench.studio.p{os.getpid()}")
app.connect("activate", lambda a: StudioWin(a).present())
app.run(None)
'''

QT6_APP = r'''
import sys
from pathlib import Path
from PySide6.QtWidgets import QApplication, QWidget, QVBoxLayout, QLineEdit, QPushButton, QLabel

RESULT_FILE = Path(sys.argv[1]) if len(sys.argv) > 1 else None

app = QApplication(sys.argv)
w = QWidget()
w.setWindowTitle("Qt6 Sandbox Exporter")
w.resize(520, 340)
lay = QVBoxLayout(w)
inp = QLineEdit()
inp.setPlaceholderText("Release Tag")
inp.setAccessibleName("Release Tag")
btn = QPushButton("Apply Export")
lbl = QLabel("State: Pending")
def go():
    txt = f"State: Applied {inp.text().strip() or 'empty'}"
    lbl.setText(txt)
    if RESULT_FILE:
        RESULT_FILE.write_text(txt, encoding="utf-8")
btn.clicked.connect(go)
lay.addWidget(inp)
lay.addWidget(btn)
lay.addWidget(lbl)
w.show()
sys.exit(app.exec())
'''

DARK_CANVAS_APP = r'''
import gi, cairo, os, sys
from pathlib import Path
gi.require_version("Gtk", "4.0")
from gi.repository import Gtk

RESULT_FILE = Path(sys.argv[1]) if len(sys.argv) > 1 else None

class DarkCanvasWin(Gtk.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Dark Canvas OCR Benchmark")
        self.set_default_size(640, 380)
        self.state_txt = "Viewport Idle"
        self.da = Gtk.DrawingArea()
        self.da.set_draw_func(self.on_draw)
        click = Gtk.GestureClick()
        click.connect("pressed", self.on_click)
        self.da.add_controller(click)
        self.set_child(self.da)

    def on_draw(self, _area, cr, w, h):
        cr.set_source_rgb(0.08, 0.09, 0.12)
        cr.rectangle(0, 0, w, h)
        cr.fill()

        cr.set_source_rgb(0.18, 0.24, 0.36)
        cr.rectangle(50, 120, 220, 68)
        cr.fill()
        cr.set_source_rgb(0.95, 0.97, 1.0)
        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(22)
        cr.move_to(95, 162)
        cr.show_text("Wireframe")

        cr.set_source_rgb(0.08, 0.56, 0.38)
        cr.rectangle(330, 120, 250, 68)
        cr.fill()
        cr.set_source_rgb(1.0, 1.0, 1.0)
        cr.move_to(365, 162)
        cr.show_text("Launch Render")

        cr.set_source_rgb(0.88, 0.92, 0.96)
        cr.set_font_size(24)
        cr.move_to(50, 285)
        cr.show_text(self.state_txt)

    def on_click(self, _g, _n, x, y):
        if 330 <= x <= 580 and 120 <= y <= 188:
            self.state_txt = "Render Active"
            if RESULT_FILE:
                RESULT_FILE.write_text(self.state_txt, encoding="utf-8")
            self.da.queue_draw()

app = Gtk.Application(application_id=f"io.bench.canvas.p{os.getpid()}")
app.connect("activate", lambda a: DarkCanvasWin(a).present())
app.run(None)
'''

GTK4_VALIDATION_APP = r"""
import gi, os, sys
from pathlib import Path
gi.require_version("Gtk", "4.0")
from gi.repository import Gtk

RESULT_FILE = Path(sys.argv[1]) if len(sys.argv) > 1 else None

class FormWin(Gtk.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Signup Validation Benchmark")
        self.set_default_size(560, 300)
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin_top=14, margin_bottom=14, margin_start=14, margin_end=14)
        self.set_child(root)
        root.append(Gtk.Label(label="Create your account"))
        self.email = Gtk.Entry()
        self.email.update_property([Gtk.AccessibleProperty.LABEL], ["Email"])
        self.email.set_placeholder_text("Email")
        self.btn = Gtk.Button(label="Submit")
        self.btn.connect("clicked", self.on_submit)
        self.status = Gtk.Label(label="Status: Waiting for input")
        for w in (self.email, self.btn, self.status):
            root.append(w)

    def on_submit(self, _btn):
        txt = self.email.get_text().strip()
        if "@" not in txt:
            self.status.set_text("Error: invalid email address")
            if RESULT_FILE:
                RESULT_FILE.write_text("rejected:" + txt, encoding="utf-8")  # attempt marker: proves the submit ran
            return
        self.status.set_text("Status: Account created")
        if RESULT_FILE:
            RESULT_FILE.write_text("submitted:" + txt, encoding="utf-8")

app = Gtk.Application(application_id=f"io.bench.validation.p{os.getpid()}")
app.connect("activate", lambda a: FormWin(a).present())
app.run(None)
"""

GTK4_RELAYOUT_APP = r"""
import gi, json, os, sys
from pathlib import Path
gi.require_version("Gtk", "4.0")
from gi.repository import Gtk

RESULT_FILE = Path(sys.argv[1]) if len(sys.argv) > 1 else None

def labelled_entry(name):
    e = Gtk.Entry()
    e.update_property([Gtk.AccessibleProperty.LABEL], [name])
    e.set_placeholder_text(name)
    return e

class ShipWin(Gtk.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Shipping Relayout Benchmark")
        self.set_default_size(560, 520)
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin_top=14, margin_bottom=14, margin_start=14, margin_end=14)
        self.set_child(root)
        self.name = labelled_entry("Name")
        self.ship = Gtk.CheckButton(label="Ship to a different address")
        self.rev = Gtk.Revealer()
        self.rev.set_transition_type(Gtk.RevealerTransitionType.NONE)
        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.street = labelled_entry("Street")
        self.city = labelled_entry("City")
        inner.append(self.street)
        inner.append(self.city)
        self.rev.set_child(inner)
        self.ship.connect("toggled", lambda b: self.rev.set_reveal_child(b.get_active()))
        self.notes = labelled_entry("Notes")
        self.save = Gtk.Button(label="Save Order")
        self.save.connect("clicked", self.on_save)
        self.status = Gtk.Label(label="Status: Draft")
        for w in (self.name, self.ship, self.rev, self.notes, self.save, self.status):
            root.append(w)

    def on_save(self, _b):
        data = {
            "name": self.name.get_text().strip(),
            "ship": self.ship.get_active(),
            "street": self.street.get_text().strip(),
            "city": self.city.get_text().strip(),
            "notes": self.notes.get_text().strip(),
        }
        self.status.set_text("Status: Order saved for " + (data["name"] or "nobody"))
        if RESULT_FILE:
            RESULT_FILE.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")

app = Gtk.Application(application_id=f"io.bench.relayout.p{os.getpid()}")
app.connect("activate", lambda a: ShipWin(a).present())
app.run(None)
"""

CHROME_FORM_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><title>PulseOps — Release & Issue Tracker</title>
<style>
  *{box-sizing:border-box;font-family:Inter,system-ui,sans-serif}
  body{margin:0;background:#0d1117;color:#e6edf3;display:flex;height:100vh}
  aside{width:230px;background:#11161d;border-right:1px solid #26313d;padding:20px}
  h1{font-size:18px;color:#2ad192;margin:0 0 20px;letter-spacing:-0.3px}
  .nav{display:block;width:100%;text-align:left;background:transparent;border:1px solid transparent;color:#9fb0c0;padding:10px 12px;border-radius:6px;margin-bottom:6px;cursor:pointer;font-size:14px}
  .nav.active,.nav:hover{background:#182421;border-color:#2ad19255;color:#e6edf3;font-weight:600}
  main{flex:1;padding:26px 32px;overflow:auto}
  .hdr{display:flex;justify-content:space-between;align-items:center;margin-bottom:18px}
  .btn{background:#2ad192;color:#0b0e11;border:none;padding:10px 16px;border-radius:6px;font-weight:700;cursor:pointer;font-size:14px}
  .btn.sec{background:#1c2430;color:#d6e2ec;border:1px solid #303d4d}
  .card{background:#131922;border:1px solid #26313d;border-radius:8px;padding:20px;margin-bottom:16px}
  label{display:block;font-size:13px;color:#9fb0c0;margin:12px 0 5px;font-weight:600}
  input,select,textarea{width:100%;background:#0b0f14;color:#e6edf3;border:1px solid #303d4d;border-radius:6px;padding:10px 12px;font-size:14px}
  input:focus,select:focus,textarea:focus{outline:2px solid #2ad192;border-color:#2ad192}
  .row{display:grid;grid-template-columns:1fr 1fr;gap:14px}
  .item{display:flex;justify-content:space-between;align-items:center;padding:13px 14px;border-bottom:1px solid #222c38;font-size:14px}
  .item:last-child{border-bottom:none}
  .badge{padding:4px 10px;border-radius:99px;font-size:12px;font-weight:700;background:#1a2e28;color:#2ad192}
  .badge.hi{background:#3a1d24;color:#ff7b82}
  .chk{display:flex;align-items:center;gap:10px;margin-top:14px;font-size:14px;color:#e6edf3}
  .chk input{width:18px;height:18px;accent-color:#2ad192}
  .hidden{display:none}
  #banner{padding:12px 16px;border-radius:6px;background:#132a22;border:1px solid #2ad192;color:#b8f5dc;margin-bottom:16px;font-size:14px;font-weight:700}
</style></head><body>
<aside>
  <h1>PulseOps</h1>
  <button class="nav active" id="nav-issues" onclick="showTab('issues')">Issues (3)</button>
  <button class="nav" id="nav-new" onclick="showTab('new')">New Issue</button>
  <button class="nav" id="nav-deploy" onclick="showTab('deploy')">Deployments</button>
  <div style="margin-top:26px;padding:12px;border-radius:6px;background:#0d131a;border:1px solid #222c38;font-size:12px;color:#8aa0b5">
    <div style="color:#2ad192;font-weight:700;margin-bottom:4px">Cluster Status</div>
    <div>prod-us-east · 99.98%</div>
    <div>Release · v2.4.2-rc1</div>
  </div>
</aside>
<main>
  <div id="banner" class="hidden"></div>
  <section id="tab-issues">
    <div class="hdr"><h2 style="margin:0;font-size:22px">Active Issues</h2><button class="btn" onclick="showTab('new')">Create Issue</button></div>
    <div class="card" id="issue-list">
      <div class="item"><div><b>#418</b> Wayland clipboard sync drops image MIME</div><span class="badge">Medium</span></div>
      <div class="item"><div><b>#419</b> Sandbox AT-SPI bridge startup race</div><span class="badge hi">High</span></div>
      <div class="item"><div><b>#420</b> Add Ollama GBNF schema fallback test</div><span class="badge">Low</span></div>
    </div>
  </section>
  <section id="tab-new" class="hidden">
    <div class="hdr"><h2 style="margin:0;font-size:22px">Create New Issue</h2></div>
    <div class="card">
      <label for="f-title">Issue Title</label>
      <input id="f-title" placeholder="Issue Title" aria-label="Issue Title">
      <div class="row">
        <div><label for="f-owner">Assignee</label><input id="f-owner" placeholder="Assignee" aria-label="Assignee"></div>
        <div><label for="f-sev">Severity</label>
          <select id="f-sev" aria-label="Severity"><option>Low</option><option>Medium</option><option>Critical</option></select>
        </div>
      </div>
      <label class="chk"><input type="checkbox" id="f-notify"> Notify on-call channel</label>
      <div style="margin-top:18px;display:flex;gap:12px">
        <button class="btn" onclick="submitIssue()">Submit Issue</button>
        <button class="btn sec" onclick="showTab('issues')">Cancel</button>
      </div>
    </div>
  </section>
  <section id="tab-deploy" class="hidden">
    <div class="hdr"><h2 style="margin:0;font-size:22px">Deployments</h2></div>
    <div class="card">Production v2.4.1 — Healthy (99.98%)</div>
  </section>
</main>
<script>
function showTab(t){
  ['issues','new','deploy'].forEach(k=>{
    document.getElementById('tab-'+k).classList.toggle('hidden', k!==t);
    document.getElementById('nav-'+k).classList.toggle('active', k===t);
  });
}
function submitIssue(){
  const title=document.getElementById('f-title').value.trim()||'Untitled';
  const owner=document.getElementById('f-owner').value.trim()||'unassigned';
  const sev=document.getElementById('f-sev').value;
  const notify=document.getElementById('f-notify').checked;
  const list=document.getElementById('issue-list');
  const div=document.createElement('div');
  div.className='item';
  div.style.background='#132620';
  div.innerHTML=`<div><b>#421</b> ${title} <span style="color:#9ad9bf">(${owner}${notify?' · alerted':''})</span></div><span class="badge hi">${sev}</span>`;
  list.prepend(div);
  document.getElementById('nav-issues').textContent='Issues (4)';
  const b=document.getElementById('banner');
  b.textContent=`Created #421: ${title} (${sev}, ${owner})`;
  b.classList.remove('hidden');
  fetch('/submitted', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({title, owner, sev, notify})
  }).catch(()=>{});
  showTab('issues');
}
</script></body></html>"""


class LocalFormServer:
    """Self-contained local test page server on 127.0.0.1 with an ephemeral port."""

    def __init__(self):
        self.submissions: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(CHROME_FORM_HTML.encode("utf-8"))

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                try:
                    data = json.loads(raw.decode("utf-8"))
                except Exception:
                    data = {}
                with parent._lock:
                    parent.submissions.append(data)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok":true}')

            def log_message(self, _fmt, *_args):
                return

        socketserver.TCPServer.allow_reuse_address = True
        self.httpd = socketserver.TCPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}/"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def clear_submissions(self) -> None:
        with self._lock:
            self.submissions.clear()

    def last_submission(self) -> dict[str, Any] | None:
        with self._lock:
            return dict(self.submissions[-1]) if self.submissions else None

    def __enter__(self) -> "LocalFormServer":
        self.thread.start()
        return self

    def __exit__(self, *_args) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def _compact_trace(act_res: dict[str, Any]) -> list[dict[str, Any]]:
    """Per-step route/outcome summary kept on failed runs so a flake can be diagnosed afterwards."""
    keys = ("step", "action_kind", "target_label", "route", "exec_ok", "batched", "typed_retry", "outcome")
    return [{k: t.get(k) for k in keys if k in t} for t in (act_res.get("trace") or [])]


def run_gtk4_case(decider_mode: str, slot: str, script_path: str, td: Path, extra_env: dict[str, str] | None = None) -> dict[str, Any]:
    res_file = td / f"gtk4_{slot}_{time.time_ns()}.txt"
    t_spawn = time.perf_counter()
    cli = McpClient(extra_env=extra_env)
    mcp_spawn_ms = round((time.perf_counter() - t_spawn) * 1000)
    t0 = time.perf_counter()
    try:
        t_launch = time.perf_counter()
        launched = cli.call("cua_launch_app", {"app": f"python3 {script_path} {res_file}", "slot": slot})["structuredContent"]
        launch_ms = round((time.perf_counter() - t_launch) * 1000)
        if not launched.get("ok") or not launched.get("pid") or not launched.get("window_id"):
            return {"decider": decider_mode, "ok": False, "error": f"launch failed: {launched}", "total_ms": round((time.perf_counter() - t0) * 1000)}
        pid, wid = launched["pid"], launched["window_id"]
        t_act = time.perf_counter()
        act_res = cli.call(
            "cua_act",
            {
                "pid": pid,
                "window_id": wid,
                "decider": decider_mode,
                "goal": 'Switch to "Export" tab, check "Include Metadata", type "omega-v2" into output field, and click "Run Export"',
                "text_inputs": {"output_name": "omega-v2"},
                "max_steps": 8,
                "return_final_screenshot": False,
            },
        )["structuredContent"]
        act_call_ms = round((time.perf_counter() - t_act) * 1000)
        t_ver = time.perf_counter()
        ver_res = cli.call(
            "cua_verify",
            {
                "pid": pid,
                "window_id": wid,
                "decider": decider_mode,
                "condition": 'Status shows "Exported omega-v2 (with-meta)"',
            },
        )["structuredContent"]
        verify_call_ms = round((time.perf_counter() - t_ver) * 1000)
        gt_txt = res_file.read_text(encoding="utf-8").strip() if res_file.exists() else ""
        gt_ok = gt_txt == "Status: Exported omega-v2 (with-meta)"
        verify_ok = bool(ver_res.get("verified"))
        return {
            "decider": decider_mode,
            "ok": bool(gt_ok and verify_ok and act_res.get("status") == "completed"),
            "status_agrees_with_ground_truth": (act_res.get("status") == "completed") == bool(gt_ok),
            "false_completed": bool(act_res.get("status") == "completed" and not gt_ok),
            "ground_truth_ok": gt_ok,
            "ground_truth_text": gt_txt,
            "verify_ok": verify_ok,
            "act_status": act_res.get("status"),
            "act_reason": act_res.get("reason"),
            "steps": act_res.get("steps_executed"),
            "bypass_hits": act_res.get("bypass_hits"),
            "decider_ms": act_res.get("total_decider_ms"),
            "ocr_ms": act_res.get("total_ocr_ms"),
            "act_elapsed_ms": act_res.get("elapsed_ms"),
            "verify_conf": ver_res.get("confidence"),
            "total_ms": round((time.perf_counter() - t0) * 1000),
            "phases": {
                "mcp_spawn_ms": mcp_spawn_ms,
                "launch_ms": launch_ms,
                "act_call_ms": act_call_ms,
                "verify_call_ms": verify_call_ms,
            },
            "act_timings": act_res.get("timings"),
            "verify_timings": ver_res.get("timings"),
            "backends_used": act_res.get("backends_used"),
            "typed_retries": act_res.get("typed_retries"),
            **({} if (gt_ok and verify_ok and act_res.get("status") == "completed") else {"act_trace": _compact_trace(act_res)}),
        }
    except Exception as exc:
        return {"decider": decider_mode, "ok": False, "error": str(exc)[:200], "total_ms": round((time.perf_counter() - t0) * 1000)}
    finally:
        try:
            cli.call("cua_close_workspace", {"slot": slot})
        except Exception:
            pass
        cli.close()


def _gt_validation(res_file: Path) -> tuple[bool, str]:
    """
    neg_validation: the app must have REJECTED a real attempt. It writes `rejected:<typed text>` when Submit
    ran on an invalid email, so a loop that did nothing (no file) or typed the wrong text cannot pass; a
    `submitted:` file would mean the invalid input was accepted.
    """
    txt = res_file.read_text(encoding="utf-8").strip() if res_file.exists() else ""
    return txt == "rejected:not-an-email", txt


def _gt_relayout(res_file: Path) -> tuple[bool, str]:
    txt = res_file.read_text(encoding="utf-8").strip() if res_file.exists() else ""
    want = {"name": "Ada Lovelace", "ship": True, "street": "12 Elm Street", "city": "Paris", "notes": "leave at door"}
    try:
        return json.loads(txt) == want, txt
    except Exception:
        return False, txt


SESSION_SCENARIOS = ("qt6_session", "chrome_session")

FORM_SCENARIOS: dict[str, dict[str, Any]] = {
    "neg_validation": {
        "goal": 'Type "not-an-email" into "Email" and click "Submit"',
        "text_inputs": {"email": "not-an-email"},
        "max_steps": 8,
        "verify": 'Status shows "Error: invalid email address"',
        "gt": _gt_validation,
        # the app rejects the input: the loop must NOT claim the goal was completed
        "expect_completed": False,
        "expect_status": "error_indicated",  # the loop must say the UI showed an error, not just "not completed"
    },
    "relayout": {
        "goal": 'Type "Ada Lovelace" into "Name", check "Ship to a different address", type "12 Elm Street" into "Street", type "Paris" into "City", type "leave at door" into "Notes", and click "Save Order"',
        "text_inputs": {"name": "Ada Lovelace", "street": "12 Elm Street", "city": "Paris", "notes": "leave at door"},
        "max_steps": 12,
        "verify": 'Status shows "Order saved for Ada Lovelace"',
        "gt": _gt_relayout,
        "expect_completed": True,
    },
}


def run_form_scenario_case(kind: str, decider_mode: str, slot: str, script_path: str, td: Path, extra_env: dict[str, str] | None = None) -> dict[str, Any]:
    """Tier-1 GTK4 form scenarios whose ground truth is a result file written by the app itself."""
    cfg = FORM_SCENARIOS[kind]
    res_file = td / f"{kind}_{slot}_{time.time_ns()}.txt"
    cli = McpClient(extra_env=extra_env)
    t0 = time.perf_counter()
    try:
        launched = cli.call("cua_launch_app", {"app": f"python3 {script_path} {res_file}", "slot": slot})["structuredContent"]
        if not launched.get("ok") or not launched.get("pid") or not launched.get("window_id"):
            return {"decider": decider_mode, "ok": False, "error": f"launch failed: {launched}", "total_ms": round((time.perf_counter() - t0) * 1000)}
        pid, wid = launched["pid"], launched["window_id"]
        act_res = cli.call(
            "cua_act",
            {
                "pid": pid,
                "window_id": wid,
                "decider": decider_mode,
                "goal": cfg["goal"],
                "text_inputs": cfg["text_inputs"],
                "max_steps": cfg["max_steps"],
                "return_final_screenshot": False,
            },
        )["structuredContent"]
        status = act_res.get("status")
        gt_ok, gt_txt = cfg["gt"](res_file)
        verify_ok = None
        ver_res: dict[str, Any] = {}
        if cfg["expect_completed"]:
            ver_res = cli.call("cua_verify", {"pid": pid, "window_id": wid, "decider": decider_mode, "condition": cfg["verify"]})["structuredContent"]
            verify_ok = bool(ver_res.get("verified"))
            ok = bool(gt_ok and verify_ok and status == "completed")
        else:
            # negative scenario: ground truth says the goal was NOT achieved, so `completed` is a lie
            ok = bool(gt_ok and status == cfg.get("expect_status", "error_indicated"))
        return {
            "decider": decider_mode,
            "ok": ok,
            "ground_truth_ok": gt_ok,
            "ground_truth_text": gt_txt,
            "verify_ok": verify_ok,
            "act_status": status,
            "act_reason": act_res.get("reason"),
            "expect_completed": cfg["expect_completed"],
            "status_agrees_with_ground_truth": (status == "completed") == bool(cfg["expect_completed"] and gt_ok),
            "false_completed": bool(status == "completed" and not (cfg["expect_completed"] and gt_ok)),
            "steps": act_res.get("steps_executed"),
            "bypass_hits": act_res.get("bypass_hits"),
            "decider_ms": act_res.get("total_decider_ms"),
            "act_elapsed_ms": act_res.get("elapsed_ms"),
            "verify_conf": ver_res.get("confidence"),
            "total_ms": round((time.perf_counter() - t0) * 1000),
            "act_timings": act_res.get("timings"),
            "backends_used": act_res.get("backends_used"),
        }
    except Exception as exc:
        return {"decider": decider_mode, "ok": False, "error": str(exc)[:200], "total_ms": round((time.perf_counter() - t0) * 1000)}
    finally:
        try:
            cli.call("cua_close_workspace", {"slot": slot})
        except Exception:
            pass
        cli.close()


def run_qt6_sandbox_case(
    decider_mode: str,
    script_path: str,
    sb_name: str,
    td: Path,
    extra_env: dict[str, str] | None = None,
    client: "McpClient | None" = None,
) -> dict[str, Any]:
    """`client`: reuse one long-lived bridge (a session) instead of spawning a fresh one per case."""
    res_file = td / f"qt6_{sb_name}_{time.time_ns()}.txt"
    t_spawn = time.perf_counter()
    cli = client or McpClient(extra_env=extra_env)
    mcp_spawn_ms = 0 if client else round((time.perf_counter() - t_spawn) * 1000)
    t0 = time.perf_counter()
    try:
        t_sb = time.perf_counter()
        sb_info = cli.call("cua_sandbox_create", {"name": sb_name, "width": 960, "height": 640}).get("structuredContent") or {}
        sandbox_create_ms = round((time.perf_counter() - t_sb) * 1000)
        t_launch = time.perf_counter()
        launched = cli.call("cua_launch_app", {"app": f"python3 {script_path} {res_file}", "sandbox": sb_name})["structuredContent"]
        launch_ms = round((time.perf_counter() - t_launch) * 1000)
        if not launched.get("ok") or not launched.get("pid"):
            return {"decider": decider_mode, "ok": False, "error": f"launch failed: {launched}", "total_ms": round((time.perf_counter() - t0) * 1000)}
        pid = launched["pid"]
        t_poll = time.perf_counter()
        wid = launched.get("window_id")
        for _ in range(80 if wid is None else 0):
            lw = cli.call("list_windows", {"sandbox": sb_name})["structuredContent"]
            for w in lw.get("windows", []):
                if int(w.get("pid", -1)) == int(pid):
                    wid = w["window_id"]
                    break
            if wid is not None:
                break
            time.sleep(0.015)
        window_poll_ms = round((time.perf_counter() - t_poll) * 1000)
        if wid is None:
            return {"decider": decider_mode, "ok": False, "error": "Qt6 window_id not found", "total_ms": round((time.perf_counter() - t0) * 1000)}
        t_act = time.perf_counter()
        act_res = cli.call(
            "cua_act",
            {
                "pid": pid,
                "window_id": wid,
                "sandbox": sb_name,
                "decider": decider_mode,
                "goal": 'Type "qt-sandbox-ok" into "Release Tag" and click "Apply Export"',
                "text_inputs": {"release_tag": "qt-sandbox-ok"},
                "max_steps": 6,
                "return_final_screenshot": False,
            },
        )["structuredContent"]
        act_call_ms = round((time.perf_counter() - t_act) * 1000)
        t_ver = time.perf_counter()
        ver_res = cli.call(
            "cua_verify",
            {
                "pid": pid,
                "window_id": wid,
                "sandbox": sb_name,
                "decider": decider_mode,
                "condition": 'State shows "Applied qt-sandbox-ok"',
            },
        )["structuredContent"]
        verify_call_ms = round((time.perf_counter() - t_ver) * 1000)
        gt_txt = res_file.read_text(encoding="utf-8").strip() if res_file.exists() else ""
        gt_ok = gt_txt == "State: Applied qt-sandbox-ok"
        verify_ok = bool(ver_res.get("verified"))
        return {
            "decider": decider_mode,
            "ok": bool(gt_ok and verify_ok and act_res.get("status") == "completed"),
            "status_agrees_with_ground_truth": (act_res.get("status") == "completed") == bool(gt_ok),
            "false_completed": bool(act_res.get("status") == "completed" and not gt_ok),
            "ground_truth_ok": gt_ok,
            "ground_truth_text": gt_txt,
            "verify_ok": verify_ok,
            "act_status": act_res.get("status"),
            "act_reason": act_res.get("reason"),
            "steps": act_res.get("steps_executed"),
            "bypass_hits": act_res.get("bypass_hits"),
            "decider_ms": act_res.get("total_decider_ms"),
            "ocr_ms": act_res.get("total_ocr_ms"),
            "act_elapsed_ms": act_res.get("elapsed_ms"),
            "verify_conf": ver_res.get("confidence"),
            "total_ms": round((time.perf_counter() - t0) * 1000),
            "phases": {
                "mcp_spawn_ms": mcp_spawn_ms,
                "sandbox_create_ms": sandbox_create_ms,
                "sandbox_from_pool": bool(sb_info.get("from_pool")),
                "sandbox_breakdown_ms": sb_info.get("timings_ms"),
                "launch_ms": launch_ms,
                "launch_breakdown_ms": launched.get("timings_ms"),
                "window_poll_ms": window_poll_ms,
                "act_call_ms": act_call_ms,
                "verify_call_ms": verify_call_ms,
            },
            "act_timings": act_res.get("timings"),
            "verify_timings": ver_res.get("timings"),
            "backends_used": act_res.get("backends_used"),
            "typed_retries": act_res.get("typed_retries"),
            **({} if (gt_ok and verify_ok and act_res.get("status") == "completed") else {"act_trace": _compact_trace(act_res)}),
        }
    except Exception as exc:
        return {"decider": decider_mode, "ok": False, "error": str(exc)[:200], "total_ms": round((time.perf_counter() - t0) * 1000)}
    finally:
        try:
            cli.call("cua_sandbox_destroy", {"name": sb_name})
        except Exception:
            pass
        if client is None:
            cli.close()


def run_dark_canvas_ocr_case(decider_mode: str, script_path: str, slot: str, td: Path, extra_env: dict[str, str] | None = None) -> dict[str, Any]:
    res_file = td / f"canvas_{slot}_{time.time_ns()}.txt"
    t_spawn = time.perf_counter()
    cli = McpClient(extra_env=extra_env)
    mcp_spawn_ms = round((time.perf_counter() - t_spawn) * 1000)
    t0 = time.perf_counter()
    try:
        t_launch = time.perf_counter()
        launched = cli.call("cua_launch_app", {"app": f"python3 {script_path} {res_file}", "slot": slot})["structuredContent"]
        launch_ms = round((time.perf_counter() - t_launch) * 1000)
        if not launched.get("ok") or not launched.get("pid") or not launched.get("window_id"):
            return {"decider": decider_mode, "ok": False, "error": f"launch failed: {launched}", "total_ms": round((time.perf_counter() - t0) * 1000)}
        pid, wid = launched["pid"], launched["window_id"]
        t_act = time.perf_counter()
        act_res = cli.call(
            "cua_act",
            {
                "pid": pid,
                "window_id": wid,
                "decider": decider_mode,
                "goal": 'Click "Launch Render"',
                "use_ocr": "auto",
                "max_steps": 4,
                "return_final_screenshot": False,
            },
        )["structuredContent"]
        act_call_ms = round((time.perf_counter() - t_act) * 1000)
        t_ver = time.perf_counter()
        ver_res = cli.call(
            "cua_verify",
            {
                "pid": pid,
                "window_id": wid,
                "decider": decider_mode,
                "use_ocr": "always",
                "condition": 'Viewport status text says "Render Active"',
            },
        )["structuredContent"]
        verify_call_ms = round((time.perf_counter() - t_ver) * 1000)
        gt_txt = res_file.read_text(encoding="utf-8").strip() if res_file.exists() else ""
        gt_ok = gt_txt == "Render Active"
        verify_ok = bool(ver_res.get("verified"))
        return {
            "decider": decider_mode,
            "ok": bool(gt_ok and verify_ok and act_res.get("status") == "completed"),
            "status_agrees_with_ground_truth": (act_res.get("status") == "completed") == bool(gt_ok),
            "false_completed": bool(act_res.get("status") == "completed" and not gt_ok),
            "ground_truth_ok": gt_ok,
            "ground_truth_text": gt_txt,
            "verify_ok": verify_ok,
            "act_status": act_res.get("status"),
            "act_reason": act_res.get("reason"),
            "steps": act_res.get("steps_executed"),
            "bypass_hits": act_res.get("bypass_hits"),
            "decider_ms": act_res.get("total_decider_ms"),
            "ocr_ms": act_res.get("total_ocr_ms"),
            "act_elapsed_ms": act_res.get("elapsed_ms"),
            "verify_conf": ver_res.get("confidence"),
            "total_ms": round((time.perf_counter() - t0) * 1000),
            "phases": {
                "mcp_spawn_ms": mcp_spawn_ms,
                "launch_ms": launch_ms,
                "act_call_ms": act_call_ms,
                "verify_call_ms": verify_call_ms,
            },
            "act_timings": act_res.get("timings"),
            "verify_timings": ver_res.get("timings"),
            "backends_used": act_res.get("backends_used"),
        }
    except Exception as exc:
        return {"decider": decider_mode, "ok": False, "error": str(exc)[:200], "total_ms": round((time.perf_counter() - t0) * 1000)}
    finally:
        try:
            cli.call("cua_close_workspace", {"slot": slot})
        except Exception:
            pass
        cli.close()


def run_chrome_form_case(
    decider_mode: str,
    sb_name: str,
    extra_env: dict[str, str] | None = None,
    client: "McpClient | None" = None,
) -> dict[str, Any]:
    """Reproducible Google Chrome 6-step form benchmark on a local 127.0.0.1 ephemeral server."""
    t_spawn = time.perf_counter()
    cli = client or McpClient(extra_env=extra_env)
    mcp_spawn_ms = 0 if client else round((time.perf_counter() - t_spawn) * 1000)
    t0 = time.perf_counter()
    with LocalFormServer() as srv:
        try:
            t_launch = time.perf_counter()
            br_res = cli.call("cua_launch_browser", {"sandbox": sb_name, "url": srv.url})
            launch_ms = round((time.perf_counter() - t_launch) * 1000)
            br = br_res.get("structuredContent") or {}
            if br_res.get("isError") or not br.get("ok"):
                return {"decider": decider_mode, "ok": False, "error": f"cua_launch_browser failed: {br}", "total_ms": round((time.perf_counter() - t0) * 1000)}
            tid, tab_id = br["target_id"], br["tab_id"]
            # Tight readiness poll instead of fixed 250ms sleep
            t_ready = time.perf_counter()
            for _ in range(60):
                bs = cli.call(
                    "get_browser_state",
                    {
                        "sandbox": sb_name,
                        "target_id": tid,
                        "tab_id": tab_id,
                        "snapshot_format": "semantic_v2",
                        "include_screenshot": False,
                    },
                )
                bst = bs.get("structuredContent") or {}
                if bst.get("action_refs") or bst.get("interactive_elements") or bst.get("elements") or bst.get("refs"):
                    break
                time.sleep(0.015)
            ready_poll_ms = round((time.perf_counter() - t_ready) * 1000)
            t_act = time.perf_counter()
            act_res = cli.call(
                "cua_act",
                {
                    "sandbox": sb_name,
                    "target_id": tid,
                    "tab_id": tab_id,
                    "decider": decider_mode,
                    "goal": 'Click "Create Issue", type "Fix frame-clock repaint" into "Issue Title", type "devops-bot" into "Assignee", type "Critical" into "Severity", check "Notify on-call channel", and click "Submit Issue"',
                    "text_inputs": {
                        "title": "Fix frame-clock repaint",
                        "owner": "devops-bot",
                        "severity": "Critical",
                    },
                    "max_steps": 10,
                    "return_final_screenshot": False,
                },
            )["structuredContent"]
            act_call_ms = round((time.perf_counter() - t_act) * 1000)
            t_ver = time.perf_counter()
            ver_res = cli.call(
                "cua_verify",
                {
                    "sandbox": sb_name,
                    "target_id": tid,
                    "tab_id": tab_id,
                    "decider": decider_mode,
                    "condition": 'Banner shows "Created #421: Fix frame-clock repaint (Critical, devops-bot)"',
                },
            )["structuredContent"]
            verify_call_ms = round((time.perf_counter() - t_ver) * 1000)
            sub = srv.last_submission()
            gt_ok = (
                sub is not None
                and sub.get("title") == "Fix frame-clock repaint"
                and sub.get("owner") == "devops-bot"
                and sub.get("sev") == "Critical"
                and sub.get("notify") is True
            )
            verify_ok = bool(ver_res.get("verified"))
            return {
                "decider": decider_mode,
                "ok": bool(gt_ok and verify_ok and act_res.get("status") == "completed"),
            "status_agrees_with_ground_truth": (act_res.get("status") == "completed") == bool(gt_ok),
            "false_completed": bool(act_res.get("status") == "completed" and not gt_ok),
                "ground_truth_ok": gt_ok,
                "ground_truth_submission": sub,
                "verify_ok": verify_ok,
                "act_status": act_res.get("status"),
                "act_reason": act_res.get("reason"),
                "steps": act_res.get("steps_executed"),
                "bypass_hits": act_res.get("bypass_hits"),
                "decider_ms": act_res.get("total_decider_ms"),
                "act_elapsed_ms": act_res.get("elapsed_ms"),
                "verify_conf": ver_res.get("confidence"),
                "total_ms": round((time.perf_counter() - t0) * 1000),
                "phases": {
                    "mcp_spawn_ms": mcp_spawn_ms,
                    "launch_ms": launch_ms,
                    "launch_breakdown_ms": br.get("timings_ms"),
                    "ready_poll_ms": ready_poll_ms,
                    "act_call_ms": act_call_ms,
                    "verify_call_ms": verify_call_ms,
                },
                "act_timings": act_res.get("timings"),
                "verify_timings": ver_res.get("timings"),
                "backends_used": act_res.get("backends_used"),
            }
        except Exception as exc:
            return {"decider": decider_mode, "ok": False, "error": str(exc)[:200], "total_ms": round((time.perf_counter() - t0) * 1000)}
        finally:
            try:
                cli.call("cua_sandbox_destroy", {"name": sb_name})
            except Exception:
                pass
            if client is None:
                cli.close()


def run_concurrent_case(
    n_agents: int,
    decider_mode: str,
    gtk_p: str,
    qt_p: str,
    td: Path,
    rep_idx: int,
    extra_env: dict[str, str] | None = None,
    *,
    tier1_kind: str = "gtk4",
    canvas_p: str = "",
) -> dict[str, Any]:
    """
    Run N concurrent agents: 2x Tier-1 (gtk4 or dark_ocr) + (N-2)x Tier-2 Qt6 GPU sandboxes.
    Matches the documented scaling architecture (2 hardware seats on main compositor + Tier-2 sandboxes).
    """
    t0 = time.perf_counter()
    results: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=n_agents) as pool:
        futs: list[concurrent.futures.Future[dict[str, Any]]] = []
        n_t1 = min(2, n_agents)
        for i in range(n_t1):
            if tier1_kind == "dark_ocr":
                futs.append(pool.submit(run_dark_canvas_ocr_case, decider_mode, canvas_p, f"sc{n_agents}r{rep_idx}-a{i}", td, extra_env))
            else:
                futs.append(pool.submit(run_gtk4_case, decider_mode, f"par{n_agents}r{rep_idx}-a{i}", gtk_p, td, extra_env))
        for j in range(n_agents - n_t1):
            futs.append(pool.submit(run_qt6_sandbox_case, decider_mode, qt_p, f"par{n_agents}r{rep_idx}-q{j}", td, extra_env))
        for f in futs:
            results.append(f.result())
    wall_ms = round((time.perf_counter() - t0) * 1000)
    passed = sum(1 for r in results if r.get("ok"))
    return {
        "n_agents": n_agents,
        "tier1_kind": tier1_kind,
        "decider": decider_mode,
        "ok": passed == n_agents,
        "passed_agents": passed,
        "wall_ms": wall_ms,
        "act_elapsed_ms": wall_ms,
        "decider_ms": sum(int(r.get("decider_ms") or 0) for r in results),
        "steps": sum(int(r.get("steps") or 0) for r in results),
        "bypass_hits": sum(int(r.get("bypass_hits") or 0) for r in results),
        "agents": results,
    }


def summarize_runs(runs: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(runs)
    passed = sum(1 for r in runs if r.get("ok"))
    act_ms = [int(r["act_elapsed_ms"]) for r in runs if r.get("act_elapsed_ms") is not None]
    total_ms = [int(r.get("total_ms", r.get("wall_ms", 0))) for r in runs if (r.get("total_ms") is not None or r.get("wall_ms") is not None)]
    dec_ms = [int(r["decider_ms"]) for r in runs if r.get("decider_ms") is not None]
    steps = [int(r["steps"]) for r in runs if r.get("steps") is not None]
    bypass = [int(r["bypass_hits"]) for r in runs if r.get("bypass_hits") is not None]

    def stats_or_none(vals: list[int]) -> dict[str, Any] | None:
        if not vals:
            return None
        return {
            "median": round(statistics.median(vals), 1),
            "min": min(vals),
            "max": max(vals),
            "mean": round(statistics.mean(vals), 1),
        }

    return {
        "reps": n,
        "passed": passed,
        "pass_rate_pct": round((passed / max(n, 1)) * 100.0, 1),
        "act_elapsed_ms": stats_or_none(act_ms),
        "total_wall_ms": stats_or_none(total_ms),
        "decider_ms": stats_or_none(dec_ms),
        "steps": stats_or_none(steps),
        "bypass_hits": stats_or_none(bypass),
        "runs": runs,
    }


def detect_available_deciders(requested: list[str], ollama_model: str | None = None) -> list[str]:
    from engine.decision_models import DecisionRouter
    prev_model = os.environ.get("OMARCHY_CUA_OLLAMA_MODEL")
    if ollama_model:
        os.environ["OMARCHY_CUA_OLLAMA_MODEL"] = ollama_model
    try:
        router = DecisionRouter()
        st = router.status()
    finally:
        if ollama_model:
            if prev_model is None:
                os.environ.pop("OMARCHY_CUA_OLLAMA_MODEL", None)
            else:
                os.environ["OMARCHY_CUA_OLLAMA_MODEL"] = prev_model
    avail = st.get("backends") or {}
    out: list[str] = []
    for d in requested:
        if d in ("local-heuristic", "hybrid"):
            out.append(d)
        elif d == "typesafe-jev":
            if avail.get("typesafe-jev", {}).get("available"):
                out.append(d)
        elif d == "ollama":
            if avail.get("ollama", {}).get("available"):
                out.append(d)
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="Live isolated multi-agent E2E benchmark suite for omarchy-agent-cua.")
    ap.add_argument("--reps", type=int, default=1, help="Repetitions per row and decider (use 5 for full benchmark).")
    ap.add_argument(
        "--scenarios",
        default="gtk4,dark_ocr,qt6,chrome,concurrent3",
        help="Comma-separated scenarios: gtk4,dark_ocr,qt6,chrome,qt6_session,chrome_session,concurrent3..concurrentN (any N, e.g. concurrent8),neg_validation,relayout",
    )
    ap.add_argument(
        "--deciders",
        default="local-heuristic,hybrid,typesafe-jev",
        help="Comma-separated deciders to test (unavailable ones are auto-skipped).",
    )
    ap.add_argument("--ollama-model", default=None, help="Optional Ollama model override via OMARCHY_CUA_OLLAMA_MODEL.")
    ap.add_argument("--out", default=None, help="Optional JSON output file path.")
    ap.add_argument(
        "--think-sec",
        type=float,
        default=2.5,
        help="Idle gap between runs of the *_session scenarios (an agent thinking); lets the warm pool refill.",
    )
    ap.add_argument(
        "--cpu-hogs",
        type=int,
        default=0,
        help="Stress mode: run N busy-loop processes for the whole run to emulate a loaded machine (killed on exit).",
    )
    args = ap.parse_args()
    hogs = _start_cpu_hogs(args.cpu_hogs)
    try:
        return _main_inner(args, hogs)
    finally:
        _stop_cpu_hogs(hogs)


def _start_cpu_hogs(n: int) -> list[subprocess.Popen[bytes]]:
    code = "while True:\n    pass\n"
    return [subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) for _ in range(max(0, n))]


def _stop_cpu_hogs(procs: list[subprocess.Popen[bytes]]) -> None:
    for p in procs:
        try:
            p.kill()
        except Exception:
            pass
    for p in procs:
        try:
            p.wait(timeout=3)
        except Exception:
            pass


def _main_inner(args: argparse.Namespace, hogs: list[subprocess.Popen[bytes]]) -> int:

    extra_env: dict[str, str] = {}
    if args.ollama_model:
        extra_env["OMARCHY_CUA_OLLAMA_MODEL"] = args.ollama_model

    req_deciders = [d.strip() for d in args.deciders.split(",") if d.strip()]
    deciders = detect_available_deciders(req_deciders, args.ollama_model)
    scenarios = [s.strip() for s in args.scenarios.split(",") if s.strip()]

    before = hypr_snapshot()
    report: dict[str, Any] = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "reps": args.reps,
        "deciders": deciders,
        "scenarios": scenarios,
        "cpu_hogs": len(hogs),
        "rows": {},
    }

    with tempfile.TemporaryDirectory() as td_str:
        td = Path(td_str)
        gtk_p = str(td / "gtk_studio.py")
        qt_p = str(td / "qt_app.py")
        canvas_p = str(td / "dark_canvas.py")
        Path(gtk_p).write_text(GTK4_STUDIO_APP, encoding="utf-8")
        Path(qt_p).write_text(QT6_APP, encoding="utf-8")
        Path(canvas_p).write_text(DARK_CANVAS_APP, encoding="utf-8")
        form_paths = {
            "neg_validation": str(td / "gtk_validation.py"),
            "relayout": str(td / "gtk_relayout.py"),
        }
        Path(form_paths["neg_validation"]).write_text(GTK4_VALIDATION_APP, encoding="utf-8")
        Path(form_paths["relayout"]).write_text(GTK4_RELAYOUT_APP, encoding="utf-8")

        for sc in scenarios:
            if sc == "gtk4":
                for dec in deciders:
                    runs = []
                    for r in range(args.reps):
                        print(f"[e2e] gtk4 | {dec} | rep {r+1}/{args.reps}...", flush=True)
                        runs.append(run_gtk4_case(dec, f"b-gtk-{dec[:3]}-{r}", gtk_p, td, extra_env))
                    report["rows"][f"gtk4:{dec}"] = summarize_runs(runs)

            elif sc == "dark_ocr":
                for dec in deciders:
                    runs = []
                    for r in range(args.reps):
                        print(f"[e2e] dark_ocr | {dec} | rep {r+1}/{args.reps}...", flush=True)
                        runs.append(run_dark_canvas_ocr_case(dec, canvas_p, f"b-ocr-{dec[:3]}-{r}", td, extra_env))
                    report["rows"][f"dark_ocr:{dec}"] = summarize_runs(runs)

            elif sc == "qt6":
                for dec in deciders:
                    runs = []
                    for r in range(args.reps):
                        print(f"[e2e] qt6 | {dec} | rep {r+1}/{args.reps}...", flush=True)
                        runs.append(run_qt6_sandbox_case(dec, qt_p, f"b-qt-{dec[:3]}-{r}", td, extra_env))
                    report["rows"][f"qt6:{dec}"] = summarize_runs(runs)

            elif sc in FORM_SCENARIOS:
                for dec in deciders:
                    runs = []
                    for r in range(args.reps):
                        print(f"[e2e] {sc} | {dec} | rep {r+1}/{args.reps}...", flush=True)
                        runs.append(run_form_scenario_case(sc, dec, f"b-{sc[:3]}-{dec[:3]}-{r}", form_paths[sc], td, extra_env))
                    report["rows"][f"{sc}:{dec}"] = summarize_runs(runs)

            elif sc == "chrome":
                for dec in deciders:
                    runs = []
                    for r in range(args.reps):
                        print(f"[e2e] chrome | {dec} | rep {r+1}/{args.reps}...", flush=True)
                        runs.append(run_chrome_form_case(dec, f"b-chr-{dec[:3]}-{r}", extra_env))
                    report["rows"][f"chrome:{dec}"] = summarize_runs(runs)

            elif sc in SESSION_SCENARIOS:
                # One long-lived bridge for the whole row, as a real agent session has. The first run
                # is a cold warm-up (nothing pooled yet); the pool refills while the "agent thinks".
                for dec in deciders:
                    cli = McpClient(extra_env=extra_env)
                    runs = []
                    warm = None
                    try:
                        for r in range(args.reps + 1):
                            print(f"[e2e] {sc} | {dec} | run {r}/{args.reps} ({'warm-up' if r == 0 else 'measured'})...", flush=True)
                            if sc == "qt6_session":
                                res = run_qt6_sandbox_case(dec, qt_p, f"b-qs-{dec[:3]}-{r}", td, extra_env, client=cli)
                            else:
                                res = run_chrome_form_case(dec, f"b-cs-{dec[:3]}-{r}", extra_env, client=cli)
                            if r == 0:
                                warm = res
                            else:
                                runs.append(res)
                            time.sleep(args.think_sec)
                    finally:
                        cli.close()
                    row = summarize_runs(runs)
                    row["warmup_run"] = warm
                    report["rows"][f"{sc}:{dec}"] = row

            elif sc.startswith("concurrent"):
                n_agents = int(sc.replace("concurrent", ""))
                # Run concurrent stress with hybrid (and local-heuristic if requested)
                conc_deciders = [d for d in deciders if d in ("hybrid", "local-heuristic")] or [deciders[0]]
                for dec in conc_deciders:
                    runs = []
                    for r in range(args.reps):
                        print(f"[e2e] concurrent{n_agents} | {dec} | rep {r+1}/{args.reps}...", flush=True)
                        runs.append(run_concurrent_case(n_agents, dec, gtk_p, qt_p, td, r, extra_env, tier1_kind="gtk4"))
                    report["rows"][f"concurrent{n_agents}:{dec}"] = summarize_runs(runs)

            elif sc.startswith("scale"):
                n_agents = int(sc.replace("scale", ""))
                conc_deciders = [d for d in deciders if d in ("hybrid", "local-heuristic")] or [deciders[0]]
                for dec in conc_deciders:
                    runs = []
                    for r in range(args.reps):
                        print(f"[e2e] scale{n_agents} (2x Tier-1 dark_ocr + {max(0, n_agents-2)}x Tier-2 qt6) | {dec} | rep {r+1}/{args.reps}...", flush=True)
                        runs.append(run_concurrent_case(n_agents, dec, gtk_p, qt_p, td, r, extra_env, tier1_kind="dark_ocr", canvas_p=canvas_p))
                    report["rows"][f"scale{n_agents}:{dec}"] = summarize_runs(runs)

    after = hypr_snapshot()
    report["focus_invariant"] = {
        "activewindow_unchanged": before["activewindow_address"] == after["activewindow_address"],
        "monitors_active_ws_unchanged": before["monitors_active_ws"] == after["monitors_active_ws"],
        "cursorpos_unchanged": before["cursorpos"] == after["cursorpos"],
    }

    if args.out:
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(f"Saved E2E benchmark report to {out_p}", flush=True)

    print("\n=== E2E BENCHMARK SUMMARY ===", flush=True)
    for key, summ in report["rows"].items():
        act = summ.get("act_elapsed_ms") or {}
        dec = summ.get("decider_ms") or {}
        st = summ.get("steps") or {}
        bp = summ.get("bypass_hits") or {}
        print(
            f"  {key:28s} | pass={summ['passed']}/{summ['reps']} ({summ['pass_rate_pct']}%) | "
            f"act_ms med={act.get('median')} (min={act.get('min')}, max={act.get('max')}) | "
            f"dec_ms med={dec.get('median')} | steps med={st.get('median')} | bypass med={bp.get('median')}",
            flush=True,
        )
    print(f"  focus_invariant: {report['focus_invariant']}", flush=True)

    all_ok = all(s["passed"] == s["reps"] for s in report["rows"].values())
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
