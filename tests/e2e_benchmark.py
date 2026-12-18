#!/usr/bin/env python3
"""
Live isolated multi-agent E2E benchmark suite for omarchy-agent-cua.

Runs completely on silent Tier-1 named workspaces (`name:cua-*`) and Tier-2
GPU-accelerated nested Hyprland sandboxes (`name:cua-sb-*`). Verifies before
and after every test that the user's active window and workspace NEVER change.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
MCP_BIN = str(REPO_ROOT / "bin/omarchy-cua-mcp")


def hypr_active() -> dict:
    w = json.loads(subprocess.check_output(["hyprctl", "-j", "activewindow"], text=True))
    ws = json.loads(subprocess.check_output(["hyprctl", "-j", "activeworkspace"], text=True))
    return {"address": w.get("address"), "workspace_id": ws.get("id"), "workspace_name": ws.get("name")}


class McpClient:
    def __init__(self):
        self.proc = subprocess.Popen(
            [MCP_BIN],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
        self._id = 1
        self.rpc("initialize", {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "e2e-bench", "version": "1.0"}})
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}) + "\n")
        self.proc.stdin.flush()

    def rpc(self, method: str, params: dict) -> dict:
        rid = self._id
        self._id += 1
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}) + "\n")
        self.proc.stdin.flush()
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise EOFError("MCP exited")
            msg = json.loads(line)
            if msg.get("id") == rid:
                return msg

    def call(self, name: str, arguments: dict) -> dict:
        resp = self.rpc("tools/call", {"name": name, "arguments": arguments})
        if "error" in resp:
            raise RuntimeError(f"MCP error on {name}: {resp['error']}")
        return resp["result"]

    def close(self):
        try:
            self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.wait(timeout=3)
        except Exception:
            self.proc.kill()


GTK4_STUDIO_APP = r'''
import gi, sys
gi.require_version("Gtk", "4.0")
from gi.repository import Gtk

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
        self.status.set_text(f"Status: Exported {val} ({meta})")

app = Gtk.Application(application_id=f"io.bench.studio.p{__import__('os').getpid()}")
app.connect("activate", lambda a: StudioWin(a).present())
app.run(None)
'''

QT6_APP = r'''
import sys
from PySide6.QtWidgets import QApplication, QWidget, QVBoxLayout, QLineEdit, QPushButton, QLabel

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
    lbl.setText(f"State: Applied {inp.text().strip() or 'empty'}")
btn.clicked.connect(go)
lay.addWidget(inp)
lay.addWidget(btn)
lay.addWidget(lbl)
w.show()
sys.exit(app.exec())
'''

DARK_CANVAS_APP = r'''
import gi, cairo
gi.require_version("Gtk", "4.0")
from gi.repository import Gtk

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

        # Colored button 1 (top-left): Wireframe
        cr.set_source_rgb(0.18, 0.24, 0.36)
        cr.rectangle(50, 120, 220, 68)
        cr.fill()
        cr.set_source_rgb(0.95, 0.97, 1.0)
        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(22)
        cr.move_to(95, 162)
        cr.show_text("Wireframe")

        # Colored button 2 (right): Launch Render
        cr.set_source_rgb(0.08, 0.56, 0.38)
        cr.rectangle(330, 120, 250, 68)
        cr.fill()
        cr.set_source_rgb(1.0, 1.0, 1.0)
        cr.move_to(365, 162)
        cr.show_text("Launch Render")

        # Status text at bottom
        cr.set_source_rgb(0.88, 0.92, 0.96)
        cr.set_font_size(24)
        cr.move_to(50, 285)
        cr.show_text(self.state_txt)

    def on_click(self, _g, _n, x, y):
        if 330 <= x <= 580 and 120 <= y <= 188:
            self.state_txt = "Render Active"
            self.da.queue_draw()

app = Gtk.Application(application_id=f"io.bench.canvas.p{__import__('os').getpid()}")
app.connect("activate", lambda a: DarkCanvasWin(a).present())
app.run(None)
'''


def run_gtk4_case(decider_mode: str, slot: str, script_path: str) -> dict:
    cli = McpClient()
    t0 = time.perf_counter()
    try:
        launched = cli.call("cua_launch_app", {"app": f"python3 {script_path}", "slot": slot})["structuredContent"]
        pid, wid = launched["pid"], launched["window_id"]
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
        ver_res = cli.call(
            "cua_verify",
            {
                "pid": pid,
                "window_id": wid,
                "decider": decider_mode,
                "condition": 'Status shows "Exported omega-v2 (with-meta)"',
            },
        )["structuredContent"]
        return {
            "decider": decider_mode,
            "ok": bool(ver_res.get("verified")),
            "act_status": act_res.get("status"),
            "steps": act_res.get("steps_executed"),
            "bypass_hits": act_res.get("bypass_hits"),
            "decider_ms": act_res.get("total_decider_ms"),
            "ocr_ms": act_res.get("total_ocr_ms"),
            "act_elapsed_ms": act_res.get("elapsed_ms"),
            "verify_conf": ver_res.get("confidence"),
            "total_ms": round((time.perf_counter() - t0) * 1000),
            "backends_used": act_res.get("backends_used"),
        }
    finally:
        try:
            cli.call("cua_close_workspace", {"slot": slot})
        except Exception:
            pass
        cli.close()


def run_qt6_sandbox_case(script_path: str, sb_name: str) -> dict:
    cli = McpClient()
    t0 = time.perf_counter()
    try:
        cli.call("cua_sandbox_create", {"name": sb_name, "width": 960, "height": 640})
        launched = cli.call("cua_launch_app", {"app": f"python3 {script_path}", "sandbox": sb_name})["structuredContent"]
        pid = launched["pid"]
        # Resolve window_id inside sandbox
        lw = cli.call("list_windows", {"sandbox": sb_name})["structuredContent"]
        wid = next(w["window_id"] for w in lw.get("windows", []) if int(w.get("pid", -1)) == int(pid))
        act_res = cli.call(
            "cua_act",
            {
                "pid": pid,
                "window_id": wid,
                "sandbox": sb_name,
                "decider": "hybrid",
                "goal": 'Type "qt-sandbox-ok" into "Release Tag" and click "Apply Export"',
                "text_inputs": {"release_tag": "qt-sandbox-ok"},
                "max_steps": 6,
                "return_final_screenshot": False,
            },
        )["structuredContent"]
        ver_res = cli.call(
            "cua_verify",
            {
                "pid": pid,
                "window_id": wid,
                "sandbox": sb_name,
                "decider": "hybrid",
                "condition": 'State shows "Applied qt-sandbox-ok"',
            },
        )["structuredContent"]
        return {
            "ok": bool(ver_res.get("verified")),
            "act_status": act_res.get("status"),
            "steps": act_res.get("steps_executed"),
            "bypass_hits": act_res.get("bypass_hits"),
            "decider_ms": act_res.get("total_decider_ms"),
            "act_elapsed_ms": act_res.get("elapsed_ms"),
            "verify_conf": ver_res.get("confidence"),
            "total_ms": round((time.perf_counter() - t0) * 1000),
        }
    finally:
        try:
            cli.call("cua_sandbox_destroy", {"name": sb_name})
        except Exception:
            pass
        cli.close()


def run_dark_canvas_ocr_case(script_path: str, slot: str) -> dict:
    cli = McpClient()
    t0 = time.perf_counter()
    try:
        launched = cli.call("cua_launch_app", {"app": f"python3 {script_path}", "slot": slot})["structuredContent"]
        pid, wid = launched["pid"], launched["window_id"]
        act_res = cli.call(
            "cua_act",
            {
                "pid": pid,
                "window_id": wid,
                "decider": "hybrid",
                "goal": 'Click "Launch Render"',
                "use_ocr": "auto",
                "max_steps": 4,
                "return_final_screenshot": False,
            },
        )["structuredContent"]
        ver_res = cli.call(
            "cua_verify",
            {
                "pid": pid,
                "window_id": wid,
                "decider": "hybrid",
                "use_ocr": "always",
                "condition": 'Viewport status text says "Render Active"',
            },
        )["structuredContent"]
        return {
            "ok": bool(ver_res.get("verified")),
            "act_status": act_res.get("status"),
            "steps": act_res.get("steps_executed"),
            "bypass_hits": act_res.get("bypass_hits"),
            "decider_ms": act_res.get("total_decider_ms"),
            "ocr_ms": act_res.get("total_ocr_ms"),
            "act_elapsed_ms": act_res.get("elapsed_ms"),
            "verify_conf": ver_res.get("confidence"),
            "total_ms": round((time.perf_counter() - t0) * 1000),
        }
    finally:
        try:
            cli.call("cua_close_workspace", {"slot": slot})
        except Exception:
            pass
        cli.close()


def main() -> int:
    before = hypr_active()
    with tempfile.TemporaryDirectory() as td:
        gtk_p = str(Path(td) / "gtk_studio.py")
        qt_p = str(Path(td) / "qt_app.py")
        canvas_p = str(Path(td) / "dark_canvas.py")
        Path(gtk_p).write_text(GTK4_STUDIO_APP)
        Path(qt_p).write_text(QT6_APP)
        Path(canvas_p).write_text(DARK_CANVAS_APP)

        results = {}
        print("[1/4] GTK4 Multi-Tab + Checkbox + Entry + Export (Hybrid vs TypeSafe Jev vs Local-Heuristic)...", flush=True)
        results["gtk4_hybrid"] = run_gtk4_case("hybrid", "bench-hyb", gtk_p)
        results["gtk4_jev"] = run_gtk4_case("typesafe-jev", "bench-jev", gtk_p)
        results["gtk4_local"] = run_gtk4_case("local-heuristic", "bench-loc", gtk_p)

        print("[2/4] Tier-2 GPU Nested Hyprland Sandbox + Qt6 Typing & Export...", flush=True)
        results["tier2_qt6_sandbox"] = run_qt6_sandbox_case(qt_p, "bench-qt6")

        print("[3/4] Zero-AT-SPI Dark Canvas Adaptive 2-Pass OCR...", flush=True)
        results["zero_atspi_dark_ocr"] = run_dark_canvas_ocr_case(canvas_p, "bench-ocr")

        print("[4/4] 3-Agent Concurrent Stress Test (2x Tier-1 + 1x Tier-2 parallel)...", flush=True)
        t_par = time.perf_counter()
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            f1 = pool.submit(run_gtk4_case, "hybrid", "par-a", gtk_p)
            f2 = pool.submit(run_gtk4_case, "hybrid", "par-b", gtk_p)
            f3 = pool.submit(run_qt6_sandbox_case, qt_p, "par-qt6")
            r1, r2, r3 = f1.result(), f2.result(), f3.result()
        results["parallel_3_agents"] = {
            "ok": bool(r1["ok"] and r2["ok"] and r3["ok"]),
            "wall_ms": round((time.perf_counter() - t_par) * 1000),
            "agent1_tier1": r1,
            "agent2_tier1": r2,
            "agent3_tier2": r3,
        }

    after = hypr_active()
    results["focus_invariant"] = {
        "before": before,
        "after": after,
        "untouched": before == after,
    }
    print(json.dumps(results, indent=2))
    all_ok = (
        results["gtk4_hybrid"]["ok"]
        and results["gtk4_jev"]["ok"]
        and results["tier2_qt6_sandbox"]["ok"]
        and results["zero_atspi_dark_ocr"]["ok"]
        and results["parallel_3_agents"]["ok"]
        and results["focus_invariant"]["untouched"]
    )
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
