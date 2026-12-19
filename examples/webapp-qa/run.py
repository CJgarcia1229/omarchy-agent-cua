#!/usr/bin/env python3
"""Agent CUA example: "smoke-test the sign-up and settings flows and tell me what is broken".

Drives a real Google Chrome (isolated throw-away profile, inside a private nested Hyprland
sandbox) through the MCP bridge, using plain-language `cua_act` goals, against the small
TaskNest web app in ./app (stdlib http.server, one deliberately planted bug).  The QA
report (report.md) is written from what the tool OBSERVED in the page, then checked
against the server's own request log / stored state.

Usage:  python3 run.py [--keep] [--record out.mp4] [--report report.md]
Exit code 0 only if ground truth is right (see check_ground_truth).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
sys.path.insert(0, str(HERE / "app"))
import server as tasknest  # noqa: E402

MCP_BIN = str(REPO / "bin/omarchy-cua-mcp")


# --------------------------------------------------------------------------- MCP client
class McpClient:
    """Minimal stdio MCP client (same wire protocol as tests/e2e_benchmark.py)."""

    def __init__(self):
        self.p = subprocess.Popen([MCP_BIN], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, text=True, bufsize=1)
        self._id = 0
        self._rpc("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                                 "clientInfo": {"name": "webapp-qa-example", "version": "1.0"}})
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}) + "\n")
        self.p.stdin.flush()

    def _rpc(self, method, params):
        self._id += 1
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self._id, "method": method, "params": params}) + "\n")
        self.p.stdin.flush()
        while True:
            line = self.p.stdout.readline()
            if not line:
                raise EOFError("MCP bridge exited")
            msg = json.loads(line)
            if msg.get("id") == self._id:
                return msg

    def call(self, name, args):
        resp = self._rpc("tools/call", {"name": name, "arguments": args})
        if "error" in resp:
            raise RuntimeError(f"{name}: {resp['error']}")
        return resp["result"].get("structuredContent") or {}

    def close(self):
        try:
            self.p.stdin.close()
            self.p.wait(timeout=3)
        except Exception:
            self.p.kill()


# --------------------------------------------------------------------------- recorder
class Recorder:
    """Grabs frames from the nested HEADLESS output ONLY (grim with the sandbox's own wayland env)."""

    def __init__(self, meta, out, fps=15):
        self.env = dict(os.environ, XDG_RUNTIME_DIR=str(meta["runtime_dir"]),
                        WAYLAND_DISPLAY=str(meta["wayland_display"]),
                        HYPRLAND_INSTANCE_SIGNATURE=str(meta["hypr_sig"]))
        self.out, self.fps, self._stop = out, fps, threading.Event()

    def start(self):
        subprocess.run(["hyprctl", "dismissnotify", "-1"], env=self.env, capture_output=True)
        self.th = threading.Thread(target=self._run, daemon=True)
        self.th.start()

    def _run(self):
        last = subprocess.run(["grim", "-t", "ppm", "-"], env=self.env, capture_output=True, check=True).stdout
        ff = subprocess.Popen(["ffmpeg", "-y", "-f", "image2pipe", "-vcodec", "ppm", "-r", str(self.fps), "-i", "-",
                               "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
                               "-movflags", "+faststart", self.out],
                              stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        nxt = time.perf_counter()
        while not self._stop.is_set():
            try:
                p = subprocess.run(["grim", "-t", "ppm", "-"], env=self.env, capture_output=True, timeout=1.0)
                if p.returncode == 0 and p.stdout:
                    last = p.stdout
            except Exception:
                pass
            try:
                ff.stdin.write(last)
            except BrokenPipeError:
                break
            nxt += 1 / self.fps
            time.sleep(max(0, nxt - time.perf_counter()))
        ff.stdin.close()
        ff.wait(timeout=30)

    def stop(self):
        self._stop.set()
        self.th.join(timeout=30)


# --------------------------------------------------------------------------- the QA "agent"
class Session:
    def __init__(self, cli, sandbox, sess, tid, tab, base):
        self.c, self.sb, self.sess, self.tid, self.tab, self.base = cli, sandbox, sess, tid, tab, base
        self.acts = []  # (goal, status, seconds)
        self.notes = {}
        self.native_driving_calls = 0  # tool calls that DRIVE the page without cua_act / cua_wait_for (reads do not count)

    def route(self):
        return {"sandbox": self.sb, "session": self.sess, "target_id": self.tid, "tab_id": self.tab}

    def act(self, goal, text_inputs=None, max_steps=10):
        t = time.perf_counter()
        r = self.c.call("cua_act", {**self.route(), "goal": goal, "text_inputs": text_inputs or {},
                                    "max_steps": max_steps, "return_final_screenshot": False})
        dt = time.perf_counter() - t
        self.acts.append((goal, r.get("status"), round(dt, 2)))
        print(f"  act [{r.get('status')}] {dt:4.1f}s  {goal}", flush=True)
        return r

    def goto(self, path):
        """Navigate / reload (typed browser tool, background only), then wait without polling by hand."""
        self.native_driving_calls += 1
        self.c.call("browser_navigate", {**self.route(), "url": self.base + path})

    def wait_text(self, text, timeout_ms=8000, gone=False):
        """cua_wait_for: block locally until the page shows (or no longer shows) `text` (no agent turns, no sleep)."""
        r = self.c.call("cua_wait_for", {**self.route(), ("text_disappears" if gone else "text_appears"): text, "timeout_ms": timeout_ms})
        print(f"  wait_for {'gone ' if gone else ''}{text!r}: {r.get('status')} after {r.get('waited_ms')} ms ({r.get('polls')} polls)", flush=True)
        return r.get("status") == "satisfied"

    def outline(self):
        bs = self.c.call("get_browser_state", {**self.route(), "snapshot_format": "semantic_v2",
                                               "include_screenshot": False})
        return bs.get("outline", "")


def field_errors(outline):
    """Validation messages: statictext lines that follow a textbox and are not that field's label."""
    errs, cur, prev = {}, None, ""
    for ln in outline.splitlines():
        s = ln.strip()[2:] if ln.strip().startswith("- ") else ln.strip()
        m = re.match(r'textbox "([^"]+)"', s)
        if m:
            cur = m.group(1)
        elif s.startswith("button"):
            cur = None
        elif cur and prev != "labeltext":
            m = re.match(r'statictext "([^"]+)"', s)
            if m:
                errs[cur] = m.group(1)
        prev = s.split(" ")[0]
    return errs


def textbox_values(outline):
    return {m.group(1): m.group(2).strip() for m in re.finditer(r'textbox "([^"]+)": ([^\[\n]*)', outline)}


def toggles(outline):
    t = {m.group(1): m.group(2) == "true" for m in re.finditer(r'checkbox "([^"]+)" \[checked="(true|false)"', outline)}
    lang = re.search(r'combobox "Language": ([^\[\n]+)', outline)
    return t, (lang.group(1).strip() if lang else None)


def status_line(outline):
    m = re.search(r'- status\s*\n\s*- statictext "([^"]+)"', outline)
    return m.group(1) if m else None


def run_qa(s: Session, st: tasknest.State, log: list):
    checks = []  # dicts: area, name, expected, observed, ok

    def check(area, name, expected, observed, ok):
        checks.append(dict(area=area, name=name, expected=expected, observed=observed, ok=bool(ok)))
        print(f"  {'PASS' if ok else 'FAIL'}  [{area}] {name}: expected {expected!r}, observed {observed!r}", flush=True)

    # ---- sign-up: bad data (client-side validation) ------------------------------------
    print("== Sign-up: bad data", flush=True)
    r = s.act('Type "ab" into Username, type "nope" into Email, type "123" into Password, '
              'type "456" into Confirm password, and click "Create account"')  # the values are stated in the goal itself
    s.notes["rejected_submit_status"] = r.get("status")  # tool behaviour, reported but not an app finding
    errs = field_errors(s.outline())
    for field, want in [("Username", "3-20"), ("Email", "valid email"), ("Password", "at least 8"), ("Confirm password", "do not match")]:
        got = errs.get(field)
        check("signup", f"bad {field} is rejected with a message", f"message mentioning '{want}'", got, got and want in got)
    n_posts = sum(1 for r in log if r.get("path") == "/api/signup")
    check("signup", "client-side validation blocks the request", "0 POSTs to the server", f"{n_posts} POSTs", n_posts == 0)

    # ---- sign-up: fix the data, validation messages must clear -------------------------
    print("== Sign-up: good data, taken username (server-side validation)", flush=True)
    s.act('Type "admin" into Username, type "qa@example.test" into Email, type "correct-horse-9" into Password, '
          'type "correct-horse-9" into Confirm password, and click "Create account"')
    s.wait_text("taken", 5000)  # the duplicate check is answered by the server, asynchronously
    errs = field_errors(s.outline())
    check("signup", "old client-side messages clear once fields are corrected",
          "only the server-side username message left", errs, set(errs) <= {"Username"})
    check("signup", "server-side check: username 'admin' is taken", "message 'already taken'",
          errs.get("Username"), "taken" in (errs.get("Username") or ""))

    print("== Sign-up: success", flush=True)
    s.act('Type "qa_tester" into Username and click "Create account"')
    s.wait_text("Welcome, qa_tester!", 5000)
    ol = s.outline()
    check("signup", "valid sign-up shows welcome page", "heading 'Welcome, qa_tester!'", "Welcome, qa_tester!" if "Welcome, qa_tester!" in ol else ol[:120],
          'heading "Welcome, qa_tester!"' in ol)

    # ---- settings -----------------------------------------------------------------------
    print("== Settings: change, save, reload", flush=True)
    s.act('Click "Settings"')
    before, lang0 = toggles(s.outline())
    check("settings", "page shows signed-in user", "Signed in as qa_tester", "qa_tester" if 'statictext "qa_tester"' in s.outline() else "guest",
          'statictext "qa_tester"' in s.outline())
    want = {"Email notifications": False, "Weekly digest": True, "Public profile": True}
    s.act('Uncheck "Email notifications", check "Weekly digest", and check "Public profile"')
    s.act('Select "Deutsch" from "Language"')
    s.act('Click "Save settings"')
    s.wait_text("Settings saved", 5000)
    msg = status_line(s.outline())
    check("settings", "save gives feedback", "Settings saved", msg, msg == "Settings saved")
    s.goto("/settings")  # reload: what the user would see next visit
    s.wait_text("Save settings")
    after, lang1 = toggles(s.outline())
    for name, exp in want.items():
        check("settings", f"'{name}' persists after reload", exp, after.get(name), after.get(name) == exp)
    check("settings", "'Language' persists after reload", "Deutsch", lang1, lang1 == "Deutsch")

    # ---- list ---------------------------------------------------------------------------
    print("== List: add and delete", flush=True)
    s.act('Click "My list"')
    s.act('Type "Buy milk" into "New item" and click "Add item"')
    s.act('Click "Delete Write release notes"')
    s.wait_text("Write release notes", 5000, gone=True)
    ol = s.outline()
    check("list", "added item is listed", "Buy milk", "present" if "Buy milk" in ol else "missing", "Buy milk" in ol)
    check("list", "deleted item is gone", "Write release notes absent", "present" if "Write release notes" in ol else "absent", "Write release notes" not in ol)
    return checks


def write_report(path: Path, checks, base_url, log):
    bad = [c for c in checks if not c["ok"]]
    areas = {}
    for c in checks:
        areas.setdefault(c["area"], []).append(c)
    L = ["# TaskNest smoke test", "",
         f"Scope: sign-up, settings and list flows, run in Chrome against {base_url} (isolated profile).",
         f"Result: {len(checks) - len(bad)}/{len(checks)} checks passed, {len(bad)} failed.", "", "## What is broken", ""]
    if not bad:
        L.append("Nothing: every observed behaviour matched expectations.")
    for c in bad:
        L.append(f"- **{c['name']}** ({c['area']}): expected `{c['expected']}`, observed `{c['observed']}`.")
        m = re.match(r"'([^']+)' persists", c["name"])
        if m:  # cross-check with the server's own request log
            key = m.group(1).lower().replace(" ", "_")
            posts = [r for r in log if r.get("path") == "/api/settings"]
            if posts and key in posts[-1]["body"]:
                L.append(f"  - Server log: the browser sent `{key}={str(posts[-1]['body'][key]).lower()}` in `POST /api/settings`, "
                         f"the server answered ok, but the stored value is `{str(posts[-1]['stored'][key]).lower()}`. "
                         "The save endpoint silently drops this field; the UI still says \"Settings saved\".")
    L += ["", "## What worked", ""]
    for area, cs in areas.items():
        good = [c for c in cs if c["ok"]]
        if good:
            L.append(f"- {area}: " + "; ".join(c["name"] for c in good))
    path.write_text("\n".join(L) + "\n", encoding="utf-8")
    return bad


def check_ground_truth(st, log, bad, report_text):
    """Independent of the tool: the server's own stored state / request log, and the report text."""
    gt = []

    def g(name, ok, detail=""):
        gt.append((name, bool(ok), detail))
        print(f"  {'PASS' if ok else 'FAIL'}  ground truth: {name} {detail}", flush=True)

    post = [r for r in log if r.get("path") == "/api/settings"]
    g("settings POST received", len(post) == 1, f"({len(post)})")
    if post:
        g("browser sent weekly_digest=true", post[-1]["body"].get("weekly_digest") is True)
    g("server did NOT store weekly_digest", st.settings["weekly_digest"] is False)
    g("server stored the other changes", st.settings["public_profile"] is True and st.settings["email_notifications"] is False
      and st.settings["language"] == "de", str(st.settings))
    g("user qa_tester was created, 'admin' stayed untouched", "qa_tester" in st.users and st.users["admin"]["email"] == "admin@example.test")
    g("server rejected the duplicate username", any(r.get("errors", {}).get("username") for r in log if r.get("path") == "/api/signup"))
    g("list state matches", [i["text"] for i in st.items] == ["Buy milk"], str(st.items))
    g("report names exactly one finding, the Weekly digest toggle", len(bad) == 1 and "Weekly digest" in bad[0]["name"])
    low = report_text.lower()
    g("report does not accuse the working features", not any(w in low.split("## what worked")[0] for w in
                                                              ("public profile", "language", "email notifications", "username", "welcome")))
    return all(ok for _, ok, _ in gt)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true", help="leave the sandbox running")
    ap.add_argument("--record", help="record the sandbox output to this .mp4")
    ap.add_argument("--report", default=str(HERE / "report.md"))
    a = ap.parse_args()

    tmp = Path(tempfile.mkdtemp(prefix="webapp-qa-"))
    log_path = tmp / "requests.jsonl"
    srv, st, base = tasknest.start(log_path)
    sb = f"sc-webapp-qa-{os.getpid()}"
    cli = McpClient()
    rec = None
    t_all = time.perf_counter()
    ok = False
    try:
        meta = cli.call("cua_sandbox_create", {"name": sb, "width": 1280, "height": 720, "show_cursor": True})
        print(f"sandbox {sb} up", flush=True)
        br = cli.call("cua_launch_browser", {"sandbox": sb, "url": base + "/signup", "session": "qa", "show_cursor": True})
        if not br.get("ok"):
            raise SystemExit(f"cua_launch_browser failed: {br}")
        time.sleep(0.8)
        if a.record:
            rec = Recorder(meta, a.record)
            rec.start()
            time.sleep(0.6)
        s = Session(cli, sb, "qa", br["target_id"], br["tab_id"], base)

        def current_log():
            return [json.loads(x) for x in log_path.read_text().splitlines()] if log_path.exists() else []

        class LiveLog(list):
            def __iter__(self_):
                return iter(current_log())

        checks = run_qa(s, st, LiveLog())
        first = s.acts[0]
        print(f"note: cua_act status for the bad-data submit was {first[1]!r} (the page showed validation errors)", flush=True)
        time.sleep(1.0)
        report = Path(a.report)
        bad = write_report(report, checks, "a local test server", current_log())
        print("\n" + report.read_text(), flush=True)
        ok = check_ground_truth(st, current_log(), bad, report.read_text())
        print(f"\nRESULT: {'PASS' if ok else 'FAIL'}  total {time.perf_counter() - t_all:.1f}s, "
              f"{len(s.acts)} cua_act calls, {sum(x[2] for x in s.acts):.1f}s in cua_act", flush=True)
        statuses = {}
        for _g, st_, _t in s.acts:
            statuses[st_] = statuses.get(st_, 0) + 1
        print("EXAMPLE_RESULT " + json.dumps({"pass": bool(ok), "seconds": round(time.perf_counter() - t_all, 1),
                                              "native_fallback_steps": s.native_driving_calls, "cua_act_calls": len(s.acts),
                                              "cua_act_statuses": statuses, "notes": s.notes}), flush=True)
    finally:
        if rec:
            rec.stop()
        if not a.keep:
            try:
                cli.call("cua_sandbox_destroy", {"name": sb})
            except Exception as e:
                print("cleanup:", e)
        cli.close()
        srv.shutdown()
        for f in tmp.glob("*"):
            f.unlink()
        tmp.rmdir()
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
