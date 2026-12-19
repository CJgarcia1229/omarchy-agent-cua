#!/usr/bin/env python3
"""
Use case: "look something up on a real public website" with Google Chrome, driven only through
the Agent CUA MCP bridge, inside a private nested Hyprland sandbox (Tier 2).

Task given to the agent:
  "Find out what year the Wayland protocol was first released and who started it, from Wikipedia;
   then open the Python docs for pathlib and tell me the signature of Path.glob."

The agent uses each site's own search box and navigation (type into the search field, pick the
suggestion / result, click a sidebar link, scroll) and reads the answer from the rendered page.
Ground truth: the facts read through the tool must (a) have the expected shape and (b) appear in
an independent plain HTTP fetch of the two pages (one request each, done by this script only to
check, never to drive the browser).

Usage:
  python3 examples/web-lookup/run.py [--keep] [--record out.mp4] [--name sandbox-name]
Exit status 0 = ground truth OK, 1 = failed.
Needs: network access, google-chrome (or chromium) installed, grim + ffmpeg when --record is used.
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests"))
sys.path.insert(0, str(REPO))
from e2e_benchmark import McpClient  # noqa: E402  (tiny stdio MCP client)

WIKI_HOME = "https://en.wikipedia.org/"
PY_DOCS_HOME = "https://docs.python.org/3/"
SESSION = "weblookup"
T0 = time.perf_counter()
STEP_LOG: list[dict] = []


def sc(res: dict) -> dict:
    return res.get("structuredContent") or res


def say(msg: str) -> None:
    print(f"[{time.perf_counter() - T0:6.1f}s] {msg}", flush=True)


class Recorder:
    """Frames grabbed with grim from the nested HEADLESS output only, piped into ffmpeg."""

    def __init__(self, sandbox: str, out: str, fps: int = 15):
        from engine.workspace_mgr import load_sandbox, sandbox_env

        self.env = sandbox_env(load_sandbox(sandbox))
        self.out, self.fps = out, fps
        self._stop = threading.Event()
        self._ready = threading.Event()

    def start(self) -> None:
        self.th = threading.Thread(target=self._run, daemon=True)
        self.th.start()
        self._ready.wait(10)

    def _grab(self, timeout=2.0):
        p = subprocess.run(["grim", "-t", "ppm", "-"], env=self.env, capture_output=True, timeout=timeout)
        return p.stdout if p.returncode == 0 and p.stdout else None

    def _run(self) -> None:
        last = self._grab(10)
        ff = subprocess.Popen(
            ["ffmpeg", "-y", "-f", "image2pipe", "-vcodec", "ppm", "-r", str(self.fps), "-i", "-",
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", self.out],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self._ready.set()
        t0, written = time.perf_counter(), 0
        while not self._stop.is_set():
            try:
                last = self._grab() or last
            except Exception:
                pass
            # real-time video: if grabbing was slow, repeat the last frame to cover the elapsed time
            due = int((time.perf_counter() - t0) * self.fps) + 1
            try:
                for _ in range(max(1, due - written)):
                    ff.stdin.write(last)
                    written += 1
            except BrokenPipeError:
                break
            time.sleep(0.02)
        try:
            ff.stdin.close()
        except Exception:
            pass
        ff.wait(timeout=60)

    def stop(self) -> None:
        self._stop.set()
        self.th.join(timeout=60)


class Browser:
    """Thin wrapper: every call goes through the MCP bridge, scoped to one sandbox + session."""

    def __init__(self, cli: McpClient, sandbox: str):
        self.cli, self.sb = cli, sandbox
        self.h: dict = {}

    DRIVING = {"scroll", "browser_navigate", "browser_click", "browser_type", "click", "type_text", "press_key", "hotkey", "run_steps"}
    native_driving = 0  # tool calls that drive the page without cua_act (reads and waits do not count)

    def call(self, name: str, **kw) -> dict:
        if name in self.DRIVING:
            Browser.native_driving += 1
        return sc(self.cli.call(name, {"sandbox": self.sb, "session": SESSION, **kw}))

    def tab(self) -> dict:
        return {"target_id": self.h["target_id"], "tab_id": self.h["tab_id"]}

    def act(self, label: str, goal: str, text_inputs: dict | None = None, max_steps: int = 8, **extra) -> dict:
        t = time.perf_counter()
        args = {**self.tab(), "goal": goal, "max_steps": max_steps, **extra}
        if text_inputs:
            args["text_inputs"] = text_inputs
        a = self.call("cua_act", **args)
        dt = time.perf_counter() - t
        STEP_LOG.append({"step": label, "status": a.get("status"), "steps": a.get("steps_executed"), "seconds": round(dt, 1)})
        say(f"cua_act {label}: {a.get('status')} in {a.get('steps_executed')} steps, {dt:.1f}s"
            + (f", dismissed overlay {a['overlays_dismissed']}" if a.get("overlays_dismissed") else ""))
        return a

    def state(self, query: str | None = None, **kw) -> dict:
        args = {**self.tab(), "snapshot_format": "semantic_v2", "include_screenshot": False, **kw}
        if query:
            args["query"] = query
        return self.call("get_browser_state", **args)

    def wait_title(self, text: str, timeout: float = 30.0) -> str:
        """Load detection with cua_wait_for: a window of this browser whose title contains `text`."""
        r = self.call("cua_wait_for", window_title=text, pid=self.h["pid"], timeout_ms=int(timeout * 1000))
        if r.get("status") != "satisfied":
            raise RuntimeError(f"window title never contained {text!r}: {r.get('unmet')}")
        return text

    def page(self) -> dict:
        return self.state().get("page") or {}

    def wait_for(self, text: str, timeout: float = 15.0) -> bool:
        """cua_wait_for: block locally (no agent turns) until the page shows `text`."""
        r = self.call("cua_wait_for", text_appears=text, timeout_ms=int(timeout * 1000), **self.tab())
        return r.get("status") == "satisfied"

    def visible_nodes(self, query: str | None = None) -> list[dict]:
        bs = self.state(query)
        return [r for r in bs.get("content_refs", []) + bs.get("refs", []) if r.get("visibility") == "in_viewport" and r.get("name")]


def http_get(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "agent-cua-example-groundtruth/1.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8", "replace")


def flat(s: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s))).strip()


def run(args) -> int:
    sb = args.name or f"sc-weblookup-{os.getpid()}"
    cli = McpClient()
    rec = None
    ok = False
    result: dict = {}
    try:
        say(f"creating sandbox {sb} (1280x720, agent cursor on)")
        info = sc(cli.call("cua_sandbox_create", {"name": sb, "width": 1280, "height": 720, "show_cursor": True}))
        say(f"sandbox up in {info.get('timings_ms', {}).get('total')} ms")
        br = Browser(cli, sb)
        if args.record:
            rec = Recorder(sb, args.record)
            rec.start()

        # ---------------- Part 1: Wikipedia ----------------
        say("launching Chrome (isolated throwaway profile) on the Wikipedia home page")
        br.h = sc(cli.call("cua_launch_browser", {"sandbox": sb, "url": WIKI_HOME, "session": SESSION, "show_cursor": True}))
        if not br.h.get("ok"):
            raise RuntimeError(f"cua_launch_browser failed: {br.h}")
        br.call("set_agent_cursor_motion", style="signature_arc", timing="fixed", glide_duration_ms=160,
                dwell_after_click_ms=40, effects={"trail": "on", "glow": "on", "ripple": "on", "squish": "on"})
        if not br.wait_for("Search Wikipedia", 20):
            raise RuntimeError("Wikipedia search box never appeared")
        time.sleep(1.5)  # the fundraising banner (about half of the loads) is injected a moment after load
        # The value and the field are stated in the goal; dismiss_overlays closes the banner first, only when one is up.
        a = br.act("type in Wikipedia search", 'Type "Wayland protocol" into "Search Wikipedia"', dismiss_overlays=True)
        if a.get("status") != "completed":
            a = br.act("type in Wikipedia search (retry)", 'Type "Wayland protocol" into "Search Wikipedia"', dismiss_overlays=True)
        if not br.wait_for("Wayland (protocol)", 8):
            raise RuntimeError("autocomplete popup with the Wayland (protocol) suggestion never appeared")
        br.act("pick autocomplete suggestion", 'Click the "Wayland (protocol)" suggestion link')
        say(f"now on: {br.wait_title('Wayland (protocol)')!r}")

        # read the infobox (top of the article), then scroll down like a reader to the Overview section
        who = year = release = None
        for _ in range(5):  # the page may still be settling right after the click
            names = [str(n["name"]).strip() for n in br.visible_nodes()]
            # infobox rows are "label" node followed by a "value" node
            nxt = lambda label: next((names[i + 1] for i, t in enumerate(names[:-1]) if t == label), None)  # noqa: E731
            who_raw, rel_raw = nxt("Original author"), nxt("Release")
            m_who = re.fullmatch(r"([A-Z][\w\u00C0-\u024F.'-]+(?: [A-Z][\w\u00C0-\u024F.'-]+)+)", who_raw or "")
            m_rel = re.match(r"(\d{1,2} [A-Z][a-z]+ (\d{4}))", rel_raw or "")
            text = " | ".join(names)
            if m_who and m_rel:
                who, release, year = m_who.group(1), m_rel.group(1), m_rel.group(2)
                break
            time.sleep(1.5)
            if br.wait_for("Maybe later", 0.1):  # the banner can also appear on the article and push the infobox down
                say("fundraising banner is covering the article")
                br.act("dismiss fundraising banner (article)", 'Scroll to the top of the page', max_steps=1, dismiss_overlays=True)
                time.sleep(1.0)
        else:
            say(f"infobox rows not found in the viewport text: {text[:300]!r}")
        br.call("scroll", pid=br.h["pid"], window_id=br.h["window_id"], direction="down", amount=16, by="line", x=500, y=400)
        time.sleep(2.5)
        say(f"read from the Wikipedia infobox: original author {who!r}, release {release!r}")
        result["wayland_initiator"], result["wayland_year"] = who, year

        # ---------------- Part 2: Python docs ----------------
        say("navigating to the Python docs home page (same tab)")
        br.call("browser_navigate", url=PY_DOCS_HOME, **br.tab())
        if not br.wait_for("Quick search", 20):
            raise RuntimeError("docs.python.org search box never appeared")
        br.act("docs quick search", 'Type "pathlib" into "Quick search" and click "Go"')
        if not br.wait_for("pathlib — Object-oriented filesystem paths", 20):
            raise RuntimeError("search results never listed pathlib")
        br.act("open pathlib result", 'Click the "pathlib — Object-oriented filesystem paths" search result link')
        say(f"now on: {br.wait_title('pathlib')!r}")
        br.act("jump to Reading directories", 'Click the "Reading directories" link in the sidebar')
        time.sleep(1.2)
        sig = None
        for n in br.visible_nodes("Path.glob"):
            if n.get("role") == "term" and str(n["name"]).startswith("Path.glob("):
                sig = n["name"]
                break
        say(f"read from the docs page: signature {sig!r}")
        result["glob_signature"] = sig

        # ---------------- Ground truth ----------------
        say("ground truth: independent HTTP fetch of both pages (one request each)")
        wiki_html = http_get("https://en.wikipedia.org/wiki/Wayland_(protocol)")
        wiki_txt = flat(wiki_html)
        doc_html = http_get("https://docs.python.org/3/library/pathlib.html")
        m2 = re.search(r'<dt class="sig sig-object py" id="pathlib\.Path\.glob">(.*?)</dt>', doc_html, re.S)
        doc_sig = flat(m2.group(1)).replace("¶", "").strip() if m2 else None
        norm = lambda s: re.sub(r"\s+", "", (s or "").replace("¶", ""))  # noqa: E731
        checks = {
            "wiki: initiator found on page": bool(who) and who in wiki_txt,
            "wiki: initiator is Kristian Hogsberg": bool(who) and who.replace("ø", "o").endswith("Hogsberg") and who.startswith("Kristian"),
            "wiki: 'Release' infobox row carries the year": bool(year) and re.search(rf"Release\s+\d{{1,2}} \w+ {year}", wiki_txt) is not None,
            "wiki: year is 2008": year == "2008",
            "docs: signature read from page": bool(sig) and sig.startswith("Path.glob(pattern"),
            "docs: identical to independent fetch": bool(sig) and bool(doc_sig) and norm(sig) == norm(doc_sig),
        }
        result["independent_signature"] = doc_sig
        for k, v in checks.items():
            say(f"  [{'PASS' if v else 'FAIL'}] {k}")
        ok = all(checks.values())
        result["checks"] = checks
        # keep the end state on screen for a moment for the recording
        time.sleep(2.5)
    except Exception as exc:  # noqa: BLE001
        say(f"ERROR: {type(exc).__name__}: {exc}")
        ok = False
        result["error"] = str(exc)
    finally:
        if rec:
            rec.stop()
            say(f"recording written to {args.record}")
        if args.keep:
            say(f"--keep: sandbox {sb} left running")
        else:
            try:
                cli.call("cua_sandbox_destroy", {"name": sb})
                say("sandbox destroyed")
            except Exception as exc:  # noqa: BLE001
                say(f"sandbox destroy failed: {exc}")
        cli.close()
    result["cua_act_steps"] = STEP_LOG
    result["total_seconds"] = round(time.perf_counter() - T0, 1)
    result["ok"] = ok
    print(json.dumps(result, indent=2, ensure_ascii=False))
    print("RESULT:", "PASS" if ok else "FAIL")
    statuses: dict = {}
    for st_ in STEP_LOG:
        statuses[st_["status"]] = statuses.get(st_["status"], 0) + 1
    print("EXAMPLE_RESULT " + json.dumps({"pass": bool(ok), "seconds": result["total_seconds"], "native_fallback_steps": Browser.native_driving,
                                          "cua_act_calls": len(STEP_LOG), "cua_act_statuses": statuses}), flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--keep", action="store_true", help="leave the sandbox running")
    ap.add_argument("--record", metavar="OUT.mp4", help="record the sandbox output while running")
    ap.add_argument("--name", help="sandbox name (default sc-weblookup-<pid>)")
    sys.exit(run(ap.parse_args()))
