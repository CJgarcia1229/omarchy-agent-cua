#!/usr/bin/env python3
"""
Live benchmark and validation for the replay cache ("muscle memory", engine/trace_memory.py).

For every scenario it runs, against a TEMPORARY store (never the real state dir):

  1. record     : memory "auto" on a fresh app           -> expect recorded, no hit
  2. replay xN  : fresh app, a DIFFERENT typed value     -> expect hit, zero decider calls, ground truth has the NEW value
     normal xN  : same fresh app + values, memory "off"  -> the baseline the replay is compared with (interleaved)
  3. mismatch   : an app instance whose initial state differs (pre-toggled / moved / pre-filled)
                  -> expect a safe fallback or a correct replay; ground truth must still be right
  4. neg_validation: the app rejects the input -> must never be recorded, must never hit

Every run asserts ground truth written by the app itself and that cua_act's status agrees with it. Tier-1 runs
sample `hyprctl` while cua_act runs to prove no hidden window ever became the active window or a visible workspace.

Everything runs on hidden `name:cua-*` workspaces or nested sandboxes through the tool's own launch paths.

  python3 tests/memory_benchmark.py --scenarios gtk4,qt6,chrome,relayout,dark_ocr,neg_validation --replays 5 \
      --out benchmarks/memory_live.json
"""

from __future__ import annotations

import argparse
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

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
for p in (str(REPO_ROOT), str(HERE)):
    if p not in sys.path:
        sys.path.insert(0, p)

import e2e_benchmark as eb  # noqa: E402
from e2e_benchmark import (  # noqa: E402
    DARK_CANVAS_APP,
    GTK4_RELAYOUT_APP,
    GTK4_STUDIO_APP,
    GTK4_VALIDATION_APP,
    QT6_APP,
    LocalFormServer,
    McpClient,
)

DECIDER = "hybrid"


# ---------------------------------------------------------------------------
# Hyprland focus sampling (Tier-1 runs live on the main compositor)
# ---------------------------------------------------------------------------

class HyprSampler:
    """Polls hyprctl while a cua_act call runs. Flags any cua-* workspace becoming active or visible."""

    def __init__(self, period: float = 0.08):
        self.period = period
        self.samples = 0
        self.violations: list[str] = []
        self.active_addresses: set[str] = set()
        self.cursor_positions: set[str] = set()
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._run, daemon=True)

    def _sample(self) -> None:
        try:
            w = json.loads(subprocess.check_output(["hyprctl", "-j", "activewindow"], text=True, timeout=2))
            mons = json.loads(subprocess.check_output(["hyprctl", "-j", "monitors"], text=True, timeout=2))
            cur = subprocess.check_output(["hyprctl", "cursorpos"], text=True, timeout=2).strip()
        except Exception:
            return
        self.samples += 1
        self.cursor_positions.add(cur)
        ws = ((w or {}).get("workspace") or {}).get("name") or ""
        if ws.startswith("cua-") or ws.startswith("name:cua-"):
            self.violations.append(f"active window on hidden workspace {ws}")
        if w and w.get("address"):
            self.active_addresses.add(str(w["address"]))
        for m in mons:
            name = ((m.get("activeWorkspace") or {}).get("name")) or ""
            if name.startswith("cua-") or name.startswith("name:cua-"):
                self.violations.append(f"monitor {m.get('name')} shows hidden workspace {name}")
            sp = ((m.get("specialWorkspace") or {}).get("name")) or ""
            if "cua-" in sp:
                self.violations.append(f"special workspace {sp} visible")

    def _run(self) -> None:
        while not self._stop.is_set():
            self._sample()
            self._stop.wait(self.period)

    def __enter__(self) -> "HyprSampler":
        self._t.start()
        return self

    def __exit__(self, *_a: Any) -> None:
        self._stop.set()
        self._t.join(timeout=3)

    def report(self) -> dict[str, Any]:
        return {
            "samples": self.samples,
            "hidden_workspace_became_visible_or_active": sorted(set(self.violations)),
            "distinct_active_windows_seen": len(self.active_addresses),
            "distinct_cursor_positions_seen": len(self.cursor_positions),
        }


# ---------------------------------------------------------------------------
# Scenario definitions
# ---------------------------------------------------------------------------

def _patch(src: str, old: str, new: str) -> str:
    assert old in src, f"patch anchor missing: {old!r}"
    return src.replace(old, new, 1)


VALUES = ["sigma-v7", "kappa-3", "delta-9", "theta-2", "zeta-5", "iota-8", "omicron-4", "rho-6", "tau-1"]
FIRST = "omega-v2"


def gtk4_gt(v: dict[str, str], txt: str) -> bool:
    return txt == f"Status: Exported {v['name']} (with-meta)"


def qt6_gt(v: dict[str, str], txt: str) -> bool:
    return txt == f"State: Applied {v['name']}"


def relayout_gt(v: dict[str, str], txt: str) -> bool:
    try:
        d = json.loads(txt)
    except Exception:
        return False
    return d == {"name": v["name"], "ship": True, "street": v["street"], "city": v["city"], "notes": v["notes"]}


def gtk_form_gt(v: dict[str, str], txt: str) -> bool:
    try:
        d = json.loads(txt)
    except Exception:
        return False
    return d == {"project": v["name"], "owner": v["owner"]}


def dark_gt(_v: dict[str, str], txt: str) -> bool:
    return txt == "Render Active"


def neg_gt(v: dict[str, str], txt: str) -> bool:
    return txt == f"rejected:{v['name']}"


GTK_FORM_APP = r"""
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

class FormWin(Gtk.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Project Form Benchmark")
        self.set_default_size(560, 380)
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin_top=14, margin_bottom=14, margin_start=14, margin_end=14)
        self.set_child(root)
        self.nb = Gtk.Notebook()
        root.append(self.nb)
        g = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
        g.append(Gtk.Label(label="Overview: nothing saved yet"))
        g.append(Gtk.Button(label="Reset Form"))
        self.nb.append_page(g, Gtk.Label(label="General"))
        d = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
        self.project = labelled_entry("Project Name")
        self.owner = labelled_entry("Owner")
        self.save = Gtk.Button(label="Save Project")
        self.save.connect("clicked", self.on_save)
        self.status = Gtk.Label(label="Status: Draft")
        for w in (self.project, self.owner, self.save, self.status):
            d.append(w)
        self.nb.append_page(d, Gtk.Label(label="Details"))

    def on_save(self, _b):
        data = {"project": self.project.get_text().strip(), "owner": self.owner.get_text().strip()}
        self.status.set_text("Status: Saved " + data["project"])
        if RESULT_FILE:
            RESULT_FILE.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")

app = Gtk.Application(application_id=f"io.bench.projform.p{os.getpid()}")
app.connect("activate", lambda a: FormWin(a).present())
app.run(None)
"""


def stabilize_app_id(src: str) -> str:
    """The benchmark apps embed their pid in the GTK application id; a real app has a stable one. Make it stable
    (and NON_UNIQUE so back-to-back instances never forward activation to a dying one)."""
    import re

    out = re.sub(
        r'Gtk\.Application\(application_id=f"(io\.bench\.\w+)\.p\{os\.getpid\(\)\}"\)',
        r'Gtk.Application(application_id="\1.mem", flags=Gio.ApplicationFlags.NON_UNIQUE)',
        src,
    )
    if out == src:
        return src
    return re.sub(r"^from gi\.repository import (.*)$", lambda m: f"from gi.repository import {m.group(1)}, Gio", out, count=1, flags=re.M)


def mk_values(i: int) -> dict[str, str]:
    base = FIRST if i == 0 else VALUES[(i - 1) % len(VALUES)]
    word = base.split("-")[0].title()
    return {"name": base, "street": f"{(i * 7) % 90 + 10} {word} Road", "city": f"City{i}x", "notes": f"note {base}", "owner": f"{word.lower()}-team"}


def _swap_canvas(s: str) -> str:
    s = _patch(s, "cr.rectangle(50, 120, 220, 68)", "cr.rectangle(360, 120, 220, 68)")
    s = _patch(s, "cr.move_to(95, 162)", "cr.move_to(405, 162)")
    s = _patch(s, "cr.rectangle(330, 120, 250, 68)", "cr.rectangle(50, 120, 250, 68)")
    s = _patch(s, "cr.move_to(365, 162)", "cr.move_to(85, 162)")
    s = _patch(s, "330 <= x <= 580", "50 <= x <= 300")
    return s


SCENARIOS: dict[str, dict[str, Any]] = {
    "gtk_form": {
        "kind": "gtk",
        "recordable": True,
        "app": GTK_FORM_APP,
        "variant_app": lambda s: _patch(s, 'self.status = Gtk.Label(label="Status: Draft")', 'self.status = Gtk.Label(label="Status: Draft")\n        GLib.idle_add(lambda: self.nb.set_current_page(1))').replace("from gi.repository import Gtk", "from gi.repository import Gtk, GLib", 1),
        "variant_desc": "the Details tab is already the active tab when the app starts (pre-flight mismatch); variant2: the Owner field is labelled Assignee (mismatch in the middle of the batch)",
        "variant2_app": lambda s: _patch(s, 'self.owner = labelled_entry("Owner")', 'self.owner = labelled_entry("Assignee")'),
        "goal": lambda v: f'Switch to "Details" tab, type "{v["name"]}" into "Project Name", type "{v["owner"]}" into "Owner", and click "Save Project"',
        "text_inputs": lambda v: {"project": v["name"], "owner": v["owner"]},
        "max_steps": 8,
        "gt": gtk_form_gt,
    },
    "gtk4": {
        "kind": "gtk",
        "app": GTK4_STUDIO_APP,
        "variant_app": lambda s: _patch(s, 'self.status = Gtk.Label(label="Status: Ready to export")', 'self.status = Gtk.Label(label="Status: Ready to export")\n        self.chk.set_active(True)'),
        "variant_desc": "Include Metadata checkbox is already checked when the app starts",
        "goal": lambda v: f'Switch to "Export" tab, check "Include Metadata", type "{v["name"]}" into output field, and click "Run Export"',
        "text_inputs": lambda v: {"output_name": v["name"]},
        "max_steps": 8,
        "gt": gtk4_gt,
    },
    "relayout": {
        "kind": "gtk",
        "app": GTK4_RELAYOUT_APP,
        "variant_app": lambda s: _patch(s, 'self.status = Gtk.Label(label="Status: Draft")', 'self.status = Gtk.Label(label="Status: Draft")\n        self.ship.set_active(True)'),
        "variant_desc": "Ship to a different address is already checked (street/city fields already revealed)",
        "goal": lambda v: (
            f'Type "{v["name"]}" into "Name", check "Ship to a different address", type "{v["street"]}" into "Street", '
            f'type "{v["city"]}" into "City", type "{v["notes"]}" into "Notes", and click "Save Order"'
        ),
        "text_inputs": lambda v: {"name": v["name"], "street": v["street"], "city": v["city"], "notes": v["notes"]},
        "max_steps": 12,
        "gt": relayout_gt,
    },
    "dark_ocr": {
        "kind": "gtk",
        "app": DARK_CANVAS_APP,
        "variant_app": _swap_canvas,
        "variant_desc": "the two canvas buttons swapped places (zero-AT-SPI canvas; target must be re-found by OCR)",
        "goal": lambda v: 'Click "Launch Render"',
        "text_inputs": lambda v: {},
        "max_steps": 4,
        "gt": dark_gt,
        "extra_act": {"use_ocr": "auto"},
    },
    "neg_validation": {
        "kind": "gtk",
        "app": GTK4_VALIDATION_APP,
        "goal": lambda v: 'Type "not-an-email" into "Email" and click "Submit"',
        "text_inputs": lambda v: {"email": "not-an-email"},
        "values_fixed": {"name": "not-an-email"},
        "max_steps": 8,
        "gt": neg_gt,
        "negative": True,
    },
    "qt6": {
        "kind": "qt",
        "app": QT6_APP,
        "variant_app": lambda s: _patch(s, 'inp.setAccessibleName("Release Tag")', 'inp.setAccessibleName("Release Tag")\ninp.setText("stale")'),
        "variant_desc": "the Release Tag field is pre-filled with stale text",
        "goal": lambda v: f'Type "{v["name"]}" into "Release Tag" and click "Apply Export"',
        "text_inputs": lambda v: {"release_tag": v["name"]},
        "max_steps": 6,
        "gt": qt6_gt,
    },
    "chrome": {
        "kind": "chrome",
        "recordable": True,
        "variant_app": True,
        "variant_desc": "Notify on-call channel is already checked and the page URL carries a query string",
        "goal": lambda v: (
            f'Click "Create Issue", type "{v["name"]} repaint" into "Issue Title", type "{v["owner"]}" into "Assignee", '
            f'type "{v["sev"]}" into "Severity", check "Notify on-call channel", and click "Submit Issue"'
        ),
        "text_inputs": lambda v: {"title": f"{v['name']} repaint", "owner": v["owner"], "severity": v["sev"]},
        "max_steps": 10,
        "gt": None,  # computed from the local server submissions
    },
}

SEVERITIES = ["Low", "Medium", "Critical"]


def mk_chrome_values(i: int) -> dict[str, str]:
    v = mk_values(i)
    v["sev"] = "Critical" if i == 0 else SEVERITIES[i % 3]
    v["owner"] = v["name"].split("-")[0] + "-bot"
    return v


# ---------------------------------------------------------------------------
# A single case
# ---------------------------------------------------------------------------

def _free_port() -> int:
    import socket

    with socket.socket() as sk:
        sk.bind(("127.0.0.1", 0))
        return sk.getsockname()[1]


FIXED_PORT = _free_port()


class PresetFormServer(LocalFormServer):
    """LocalFormServer whose page can start with the notify checkbox already ticked."""

    def __init__(self, preset_notify: bool = False):
        super().__init__()
        # A real site has a stable origin (host:port). LocalFormServer binds an ephemeral port per instance, which would
        # make every run a different origin and no recipe could ever match. Re-bind to one port per benchmark process.
        self.httpd.server_close()
        # Threaded: Chrome opens idle preconnect sockets, and a single-threaded server would block the page's POST behind one.
        class _Threaded(socketserver.ThreadingMixIn, socketserver.TCPServer):
            daemon_threads = True
            allow_reuse_address = True

        self.httpd = _Threaded(("127.0.0.1", FIXED_PORT), self.httpd.RequestHandlerClass)
        self.port = FIXED_PORT
        self.url = f"http://127.0.0.1:{FIXED_PORT}/"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        parent = self
        parent.preset = preset_notify
        orig = self.httpd.RequestHandlerClass

        class H(orig):  # type: ignore[misc, valid-type]
            def do_GET(self):  # noqa: N802
                html = eb.CHROME_FORM_HTML
                if parent.preset:
                    html = html.replace('id="f-notify">', 'id="f-notify" checked>', 1)
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(html.encode("utf-8"))

        self.httpd.RequestHandlerClass = H
        self.httpd.handle_error = lambda *_a, **_k: None  # a closed browser connection is not worth a traceback


def _compact(act: dict[str, Any]) -> list[dict[str, Any]]:
    keys = ("step", "action_kind", "target_label", "route", "exec_ok", "batched", "outcome")
    return [{k: t.get(k) for k in keys if k in t} for t in (act.get("trace") or [])]


def run_case(
    scn_name: str,
    scn: dict[str, Any],
    *,
    memory: str,
    values: dict[str, str],
    store: Path,
    td: Path,
    variant: Any = False,
    slot_tag: str = "m",
) -> dict[str, Any]:
    kind = scn["kind"]
    env = {"OMARCHY_CUA_MEMORY_FILE": str(store)}
    tag = f"{slot_tag}-{time.time_ns() % 10**8}"
    res_file = td / f"{scn_name}_{tag}.txt"
    t0 = time.perf_counter()
    cli = McpClient(extra_env=env)
    out: dict[str, Any] = {"memory_mode": memory, "variant": variant, "values": values.get("name")}
    srv: PresetFormServer | None = None
    sb_name = None
    slot = None
    try:
        if kind in ("gtk", "qt"):
            src = scn["app"]
            if variant == "v2":
                src = scn["variant2_app"](src)
            elif variant:
                src = scn["variant_app"](src)
            script = td / f"{scn_name}_{variant or 'n'}.py"
            script.write_text(stabilize_app_id(src), encoding="utf-8")
            if kind == "gtk":
                slot = f"mb-{tag}"
                launched = cli.call("cua_launch_app", {"app": f"python3 {script} {res_file}", "slot": slot})["structuredContent"]
                if not (launched.get("ok") and launched.get("pid") and launched.get("window_id")):
                    return {**out, "ok": False, "error": f"launch failed: {launched}"}
                target = {"pid": launched["pid"], "window_id": launched["window_id"]}
            else:
                sb_name = f"mb-{tag}"
                cli.call("cua_sandbox_create", {"name": sb_name, "width": 960, "height": 640})
                launched = cli.call("cua_launch_app", {"app": f"python3 {script} {res_file}", "sandbox": sb_name})["structuredContent"]
                if not (launched.get("ok") and launched.get("pid")):
                    return {**out, "ok": False, "error": f"launch failed: {launched}"}
                wid = launched.get("window_id")
                for _ in range(120 if wid is None else 0):
                    for w in cli.call("list_windows", {"sandbox": sb_name})["structuredContent"].get("windows", []):
                        if int(w.get("pid", -1)) == int(launched["pid"]):
                            wid = w["window_id"]
                    if wid is not None:
                        break
                    time.sleep(0.05)
                if wid is None:
                    return {**out, "ok": False, "error": "window not found"}
                target = {"pid": launched["pid"], "window_id": wid, "sandbox": sb_name}
        else:  # chrome
            srv = PresetFormServer(preset_notify=variant)
            srv.__enter__()
            sb_name = f"mb-{tag}"
            url = srv.url + ("?preset=1&utm=zzq" if variant else "")
            br = cli.call("cua_launch_browser", {"sandbox": sb_name, "url": url}).get("structuredContent") or {}
            if not br.get("ok"):
                return {**out, "ok": False, "error": f"launch_browser failed: {br}"}
            tid, tab = br["target_id"], br["tab_id"]
            for _ in range(80):
                bst = cli.call(
                    "get_browser_state",
                    {"sandbox": sb_name, "target_id": tid, "tab_id": tab, "snapshot_format": "semantic_v2", "include_screenshot": False},
                ).get("structuredContent") or {}
                if bst.get("action_refs") or bst.get("interactive_elements") or bst.get("elements") or bst.get("refs"):
                    break
                time.sleep(0.03)
            target = {"sandbox": sb_name, "target_id": tid, "tab_id": tab}

        params = {
            **target,
            "decider": DECIDER,
            "goal": scn["goal"](values),
            "text_inputs": scn["text_inputs"](values),
            "max_steps": scn["max_steps"],
            "return_final_screenshot": False,
            "memory": memory,
            **(scn.get("extra_act") or {}),
        }
        sampler = HyprSampler() if kind == "gtk" else None
        t_act = time.perf_counter()
        if sampler:
            with sampler:
                act = cli.call("cua_act", params)["structuredContent"]
        else:
            act = cli.call("cua_act", params)["structuredContent"]
        act_wall = round((time.perf_counter() - t_act) * 1000)

        if kind == "chrome":
            sub = srv.last_submission() if srv else None
            ti = params["text_inputs"]
            gt_ok = bool(
                sub
                and sub.get("title") == ti["title"]
                and sub.get("owner") == ti["owner"]
                and sub.get("sev") == ti["severity"]
                and sub.get("notify") is True
                and len(srv.submissions) == 1
            )
            gt_txt = json.dumps(sub, sort_keys=True) if sub else ""
        else:
            gt_txt = res_file.read_text(encoding="utf-8").strip() if res_file.exists() else ""
            gt_ok = bool(scn["gt"](values, gt_txt))

        negative = bool(scn.get("negative"))
        status = act.get("status")
        mem = act.get("memory") or {}
        expect_status = "error_indicated" if negative else "completed"
        goal_achieved = gt_ok and not negative
        ok = bool(gt_ok and status == expect_status)
        out.update(
            {
                "ok": ok,
                "ground_truth_ok": gt_ok,
                "ground_truth_text": gt_txt,
                "act_status": status,
                "status_agrees_with_ground_truth": (status == "completed") == goal_achieved,
                "false_completed": bool(status == "completed" and not goal_achieved),
                "act_reason": (act.get("reason") or "")[:160],
                "act_elapsed_ms": act.get("elapsed_ms"),
                "act_call_wall_ms": act_wall,
                "decider_ms": act.get("total_decider_ms"),
                "steps": act.get("steps_executed"),
                "steps_replayed": act.get("steps_replayed"),
                "steps_decided": act.get("steps_decided"),
                "memory_hit": bool(act.get("memory_hit")),
                "memory": {k: mem.get(k) for k in ("hit", "match_type", "recorded", "record_skip_reason", "fallback", "fallback_reason", "quarantined", "error")},
                "backends_used": act.get("backends_used"),
                "trace": _compact(act),
            }
        )
        if sampler:
            out["hypr"] = sampler.report()
        out["total_ms"] = round((time.perf_counter() - t0) * 1000)
        return out
    except Exception as exc:  # noqa: BLE001
        return {**out, "ok": False, "error": str(exc)[:300], "total_ms": round((time.perf_counter() - t0) * 1000)}
    finally:
        try:
            if slot:
                cli.call("cua_close_workspace", {"slot": slot})
            if sb_name:
                cli.call("cua_sandbox_destroy", {"name": sb_name})
        except Exception:
            pass
        if srv:
            srv.__exit__()
        cli.close()


# ---------------------------------------------------------------------------
# Scenario driver
# ---------------------------------------------------------------------------

def stats(vals: list[Any]) -> dict[str, Any] | None:
    vals = [v for v in vals if v is not None]
    if not vals:
        return None
    return {"median": round(statistics.median(vals), 1), "min": min(vals), "max": max(vals), "n": len(vals)}


def privacy_scan(store: Path, forbidden: list[str]) -> dict[str, Any]:
    res: dict[str, Any] = {"store_exists": store.exists()}
    if not store.exists():
        res["clean"] = True
        res["note"] = "no store file (nothing recorded)"
        return res
    text = store.read_text(encoding="utf-8")
    hits = [f for f in forbidden if f and f.lower() in text.lower()]
    mode = oct(store.stat().st_mode & 0o777)
    dmode = oct(store.parent.stat().st_mode & 0o777)
    lock = store.parent / f"{store.name}.lock"
    lmode = oct(lock.stat().st_mode & 0o777) if lock.exists() else None
    bad_identity = []
    for rcp in load_recipes(store):
        ident = rcp.get("app_identity") or {}
        for k in ("origin", "path_pattern", "app_id"):
            if any(ch in str(ident.get(k) or "") for ch in "?#@"):
                bad_identity.append(k)
    hits = hits + [f"identity:{k}" for k in bad_identity]
    res.update(
        {
            "forbidden_strings_found": hits,
            "file_mode": mode,
            "dir_mode": dmode,
            "lock_mode": lmode,
            "clean": (not hits) and mode == "0o600" and dmode == "0o700" and lmode in (None, "0o600"),
            "bytes": len(text.encode()),
        }
    )
    return res


def load_recipes(store: Path) -> list[dict[str, Any]]:
    if not store.exists():
        return []
    doc = json.loads(store.read_text())
    recipes = doc.get("recipes") or {}
    return list(recipes.values()) if isinstance(recipes, dict) else list(recipes)


def run_scenario(name: str, replays: int, mismatches: int, td: Path) -> dict[str, Any]:
    scn = SCENARIOS[name]
    is_chrome = scn["kind"] == "chrome"
    mkv = mk_chrome_values if is_chrome else mk_values
    store = td / f"store-{name}" / "memory" / "recipes.json"  # parent dirs intentionally absent: the store must create them 0700
    row: dict[str, Any] = {"scenario": name, "variant": scn.get("variant_desc")}
    all_runs: list[dict[str, Any]] = []

    def go(label: str, **kw: Any) -> dict[str, Any]:
        r = run_case(name, scn, store=store, td=td, **kw)
        r["label"] = label
        all_runs.append(r)
        h = "HIT " if r.get("memory_hit") else "miss"
        m = r.get("memory") or {}
        print(
            f"[mem] {name:14s} {label:15s} mode={kw.get('memory'):6s} ok={r.get('ok')} {h} status={r.get('act_status')} "
            f"act_ms={r.get('act_elapsed_ms')} wall={r.get('act_call_wall_ms')} dec_ms={r.get('decider_ms')} "
            f"rec={m.get('recorded')} fb={m.get('fallback')} {r.get('error', '')}",
            flush=True,
        )
        return r

    if scn.get("negative"):
        v = scn["values_fixed"]
        go("neg-1", memory="auto", values=v)
        go("neg-2", memory="auto", values=v)
        row["runs"] = all_runs
        row["never_recorded"] = not any((r.get("memory") or {}).get("recorded") for r in all_runs)
        row["never_hit"] = not any(r.get("memory_hit") for r in all_runs)
        row["store_has_recipes"] = bool(load_recipes(store))
        row["record_skip_reasons"] = [(r.get("memory") or {}).get("record_skip_reason") for r in all_runs]
        row["privacy"] = privacy_scan(store, [v["name"]])
        row["all_ok"] = all(r.get("ok") for r in all_runs) and row["never_recorded"] and row["never_hit"] and not row["store_has_recipes"]
        return row

    rec = go("record", memory="auto", values=mkv(0), slot_tag="r")
    row["record"] = {
        "ok": bool(rec.get("ok")),
        "recorded": bool((rec.get("memory") or {}).get("recorded")),
        "hit": bool(rec.get("memory_hit")),
        "skip_reason": (rec.get("memory") or {}).get("record_skip_reason"),
    }
    recordable = bool(scn.get("recordable"))
    row["expected_recordable"] = recordable
    if not recordable:
        # These apps are driven through OCR/pixel targets (no accessibility elements for some control): the cache
        # must refuse to record them, and must therefore never hit. Two follow-up runs prove that.
        replays = min(replays, 2)
    normals, replay_runs = [], []
    for i in range(1, replays + 1):
        vals = mkv(i)
        normals.append(go(f"normal-{i}", memory="off", values=vals, slot_tag=f"n{i}"))
        replay_runs.append(go(f"replay-{i}", memory="auto", values=vals, slot_tag=f"p{i}"))
    mism: list[dict[str, Any]] = []
    base_variant = None
    if recordable and scn.get("variant_app"):
        base_variant = go("normal-variant", memory="off", values=mkv(replays + 1), variant=True, slot_tag="nv")
        for j in range(mismatches):
            mism.append(go(f"mismatch-{j+1}", memory="auto", values=mkv(replays + 2 + j), variant=True, slot_tag=f"x{j}"))
        if scn.get("variant2_app"):
            row["normal_loop_on_variant2"] = go("normal-variant2", memory="off", values=mkv(replays + 8), variant="v2", slot_tag="nw")
            for j in range(mismatches):
                mism.append(go(f"mismatch-mid-{j+1}", memory="auto", values=mkv(replays + 9 + j), variant="v2", slot_tag=f"y{j}"))
    row["recipes_after"] = [
        {
            "id": r.get("id"),
            "steps": len(r.get("steps") or []),
            "stats": {k: (r.get("stats") or {}).get(k) for k in ("success_count", "failure_count", "consecutive_failures", "quarantined", "baseline_elapsed_ms", "avg_replay_ms")},
        }
        for r in load_recipes(store)
    ]

    hits = [r for r in replay_runs if r.get("memory_hit") and not (r.get("memory") or {}).get("fallback")]
    row["normal_loop"] = {
        "act_elapsed_ms": stats([r.get("act_elapsed_ms") for r in normals if r.get("ok")]),
        "act_call_wall_ms": stats([r.get("act_call_wall_ms") for r in normals if r.get("ok")]),
        "decider_ms": stats([r.get("decider_ms") for r in normals if r.get("ok")]),
        "steps": stats([r.get("steps") for r in normals if r.get("ok")]),
        "correct": sum(1 for r in normals if r.get("ok")),
        "n": len(normals),
    }
    row["replay"] = {
        "act_elapsed_ms": stats([r.get("act_elapsed_ms") for r in hits if r.get("ok")]),
        "act_call_wall_ms": stats([r.get("act_call_wall_ms") for r in hits if r.get("ok")]),
        "decider_ms_values": [r.get("decider_ms") for r in replay_runs],
        "hit_rate": f"{len(hits)}/{len(replay_runs)}",
        "hits_with_zero_decider": sum(1 for r in hits if (r.get("decider_ms") or 0) == 0 and (r.get("steps_decided") or 0) == 0),
        "correct": sum(1 for r in replay_runs if r.get("ok")),
        "n": len(replay_runs),
        "all_ground_truth_new_value": all(r.get("ground_truth_ok") for r in replay_runs),
        "misses": [{"label": r["label"], "memory": r.get("memory"), "act_status": r.get("act_status")} for r in replay_runs if r not in hits],
    }
    nl, rp = row["normal_loop"]["act_call_wall_ms"], row["replay"]["act_call_wall_ms"]
    if nl and rp and nl["median"]:
        row["replay_vs_normal_median_wall_ratio"] = round(rp["median"] / nl["median"], 3)
    nle, rpe = row["normal_loop"]["act_elapsed_ms"], row["replay"]["act_elapsed_ms"]
    if nle and rpe and nle["median"]:
        row["replay_vs_normal_median_elapsed_ratio"] = round(rpe["median"] / nle["median"], 3)
    row["mismatch"] = {
        "normal_loop_on_variant": base_variant,
        "runs": mism,
        "all_ground_truth_ok": all(r.get("ground_truth_ok") for r in mism) if mism else None,
        "all_status_agrees": all(r.get("status_agrees_with_ground_truth") for r in mism) if mism else None,
        "fallbacks": sum(1 for r in mism if (r.get("memory") or {}).get("fallback")),
        "hits_without_fallback": sum(1 for r in mism if r.get("memory_hit") and not (r.get("memory") or {}).get("fallback")),
    }
    row["hypr_violations"] = sorted({v for r in all_runs for v in ((r.get("hypr") or {}).get("hidden_workspace_became_visible_or_active") or [])})
    row["runs"] = all_runs
    forbidden = {str(v) for i in range(0, replays + 6) for v in mkv(i).values()}
    # The origin (scheme://host:port) is stored by design as the browser recipe identity; query strings, fragments,
    # window/page titles, typed values and local paths must never be.
    forbidden |= {
        "Agent Studio", "Shipping Relayout", "Dark Canvas", "Qt6 Sandbox", "Project Form", "PulseOps", "Release & Issue",
        "utm=zzq", "preset=1", str(td), "/tmp", "/home", "stale",
    }
    row["privacy"] = privacy_scan(store, sorted(forbidden))
    stored = load_recipes(store)
    if stored:
        # one real stored recipe, verbatim, so the on-disk format can be reviewed
        row["stored_recipe_example"] = json.loads(json.dumps(stored[0]))
    if recordable:
        # safe = never a wrong write and never a false "completed": the app either ends in the exactly-correct state or
        # was left without a result (e.g. the goal is impossible on that variant)
        mismatch_safe = all(
            ((r.get("ground_truth_ok") or not r.get("ground_truth_text")) and not r.get("false_completed")) for r in mism
        )
        row["mismatch"]["all_safe"] = mismatch_safe
        row["all_ok"] = bool(
            all(r.get("ok") for r in all_runs if not r.get("variant"))
            and mismatch_safe
            and row["record"]["recorded"]
            and not row["record"]["hit"]
            and row["replay"]["hit_rate"] == f"{replays}/{replays}"
            and not row["hypr_violations"]
            and row["privacy"].get("clean", False)
        )
    else:
        row["all_ok"] = bool(
            all(r.get("ok") for r in all_runs)
            and not row["record"]["recorded"]
            and not any(r.get("memory_hit") for r in all_runs)
            and not load_recipes(store)
            and not row["hypr_violations"]
            and row["privacy"].get("clean", False)
        )
    return row


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scenarios", default="gtk_form,chrome,gtk4,qt6,relayout,dark_ocr,neg_validation")
    ap.add_argument("--replays", type=int, default=5)
    ap.add_argument("--mismatches", type=int, default=2)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    before = eb.hypr_snapshot()
    report: dict[str, Any] = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "decider": DECIDER,
        "replays_per_scenario": args.replays,
        "mismatch_runs_per_scenario": args.mismatches,
        "store": "temporary directory per scenario (never the real state dir)",
        "rows": {},
    }
    td = Path(tempfile.mkdtemp(prefix="mem-bench-", dir=os.environ.get("TMPDIR") or "/tmp"))
    os.chmod(td, 0o700)
    try:
        for name in [s.strip() for s in args.scenarios.split(",") if s.strip()]:
            report["rows"][name] = run_scenario(name, args.replays, args.mismatches, td)
    finally:
        import shutil

        shutil.rmtree(td, ignore_errors=True)
    after = eb.hypr_snapshot()
    report["focus_invariant"] = {
        "activewindow_unchanged": before["activewindow_address"] == after["activewindow_address"],
        "monitors_active_ws_unchanged": before["monitors_active_ws"] == after["monitors_active_ws"],
        "note": "the active window may legitimately change if the user works during the run; hidden-workspace violations are tracked per run",
    }
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(report, indent=2, default=str) + "\n", encoding="utf-8")
        print(f"saved {args.out}")
    print("\n=== MEMORY BENCHMARK SUMMARY ===")
    for n, r in report["rows"].items():
        if "replay" not in r:
            print(f"  {n:15s} all_ok={r['all_ok']} never_recorded={r.get('never_recorded')} never_hit={r.get('never_hit')}")
            continue
        print(
            f"  {n:15s} all_ok={r['all_ok']} recorded={r['record']['recorded']} hit_rate={r['replay']['hit_rate']} "
            f"normal_wall={(r['normal_loop']['act_call_wall_ms'] or {}).get('median')} replay_wall={(r['replay']['act_call_wall_ms'] or {}).get('median')} "
            f"mismatch_fallbacks={r['mismatch']['fallbacks']}"
        )
    return 0 if all(r.get("all_ok") for r in report["rows"].values()) else 1


if __name__ == "__main__":
    sys.exit(main())
