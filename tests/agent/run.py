#!/usr/bin/env python3
"""
Real agent, real apps, one sentence of instruction. Runs headless Claude Code with exactly one MCP server and no other
tools, then checks the produced file independently.

  tests/agent/run.py freecad blender --tools desk            # the lean server
  tests/agent/run.py freecad --tools legacy --model sonnet   # the 1.x 92-tool bridge, same goal, same model

This spends real model usage.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(HERE))
from tasks import TASKS

SERVERS = {"desk": "bin/agent-desk-mcp", "legacy": "bin/omarchy-cua-mcp"}


def run(name: str, tools: str, model: str, limit: int, keep: Path | None) -> dict:
    task = TASKS[name]
    out = Path(tempfile.mkdtemp(prefix=f"agent-{name}-"))
    url, web = "", None
    if task.get("server"):
        web = subprocess.Popen([sys.executable, "-u", str(ROOT / task["server"] / "server.py"), "0"], stdout=subprocess.PIPE, text=True, cwd=out)
        import re

        url = re.search(r"http://\S+", web.stdout.readline() or "").group(0)
    goal = task["goal"].format(out=out, url=url)
    cfg = {"mcpServers": {"desk": {"command": str(ROOT / SERVERS[tools]), "args": []}}}
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "ANTHROPIC_"))}
    cmd = ["claude", "-p", goal, "--model", model, "--output-format", "stream-json", "--verbose", "--strict-mcp-config", "--mcp-config", json.dumps(cfg),
           "--tools", "", "--allowedTools", "mcp__desk", "--setting-sources", "", "--no-session-persistence"]
    t0 = time.time()
    log = (keep or out) / f"{name}-{tools}-{int(t0)}.jsonl"
    p = subprocess.Popen(cmd, cwd=out, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, text=True)
    timer = threading.Timer(limit, p.terminate)
    timer.start()
    calls, tool_s, final, pending = 0, 0.0, {}, {}
    with open(log, "w") as fh:
        fh.write(json.dumps({"_t0": t0}) + "\n")
        for line in p.stdout:
            now = time.time()
            try:
                ev = json.loads(line)
            except ValueError:
                fh.write(line)
                continue
            for c in (ev.get("message") or {}).get("content") or []:
                if not isinstance(c, dict):
                    continue
                if c.get("type") == "tool_use":
                    calls += 1
                    pending[c["id"]] = now
                elif c.get("type") == "tool_result":
                    tool_s += now - pending.pop(c.get("tool_use_id"), now)
                    for part in c.get("content") if isinstance(c.get("content"), list) else []:
                        if part.get("type") == "image":
                            part["source"] = {"omitted": True}
            ev["_t"] = round(now - t0, 1)
            fh.write(json.dumps(ev) + "\n")
            if ev.get("type") == "result":
                final = ev
    p.wait()
    timer.cancel()
    wall = time.time() - t0
    if web:
        web.kill()
    try:
        ok, why = task["check"](out, str(final.get("result") or ""))
    except Exception as exc:
        ok, why = False, f"{type(exc).__name__}: {exc}"
    u = final.get("usage") or {}
    return {
        "task": name, "tools": tools, "model": model, "pass": bool(ok), "check": why, "seconds": round(wall, 1), "calls": calls, "tool_seconds": round(tool_s, 1),
        "turns": final.get("num_turns"), "input_tokens": sum(u.get(k) or 0 for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")),
        "output_tokens": u.get("output_tokens"), "cost_usd": round(final.get("total_cost_usd") or 0, 3), "timed_out": wall >= limit, "log": str(log),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("tasks", nargs="+", choices=sorted(TASKS))
    ap.add_argument("--tools", default="desk", choices=sorted(SERVERS))
    ap.add_argument("--model", default="sonnet")
    ap.add_argument("--limit", type=int, default=600)
    ap.add_argument("--jobs", type=int, default=2)
    ap.add_argument("--logs", type=Path)
    ap.add_argument("--out", type=Path)
    a = ap.parse_args()
    if a.logs:
        a.logs.mkdir(parents=True, exist_ok=True)
    from concurrent.futures import ThreadPoolExecutor

    rows = []
    with ThreadPoolExecutor(a.jobs) as ex:
        for r in ex.map(lambda t: run(t, a.tools, a.model, a.limit, a.logs), a.tasks):
            print(json.dumps(r), flush=True)
            rows.append(r)
    if a.out:
        old = json.loads(a.out.read_text()) if a.out.exists() else []
        a.out.write_text(json.dumps(old + rows, indent=1) + "\n")


if __name__ == "__main__":
    main()
