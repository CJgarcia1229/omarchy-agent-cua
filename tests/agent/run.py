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
from tasks import AGAIN, TASKS

SERVERS = {"desk": "bin/agent-desk-mcp", "legacy": "bin/omarchy-cua-mcp"}


def twice(name: str, *a, **k) -> list[dict]:
    """A job, and the same job with other values by an agent that never saw the first one. Only the desk remembers."""
    state = _state()
    return [run(name, *a, **k, state=state, hint=" I will need this again with other values, so have it remembered."), run(name, *a, **k, state=state, again=True)]


def _state() -> Path:
    """A memory of its own, so that neither the user's jobs nor those of an earlier run help. Shader caches are shared."""
    state = Path(tempfile.mkdtemp(prefix="agent-state-"))
    real = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "agent-desk" / "cache"
    (state / "agent-desk").mkdir(mode=0o700)
    if real.is_dir():
        (state / "agent-desk" / "cache").symlink_to(real)
    return state


def run(name: str, tools: str, model: str, limit: int, keep: Path | None, effort: str | None = None, *, state: Path | None = None, again: bool = False, hint: str = "") -> dict:
    task = {**TASKS[name], **(AGAIN[name] if again else {})}
    out = Path(tempfile.mkdtemp(prefix=f"agent-{name}-"))
    url, web = "", None
    if task.get("server"):
        web = subprocess.Popen([sys.executable, "-u", str(ROOT / task["server"] / "server.py"), "0"], stdout=subprocess.PIPE, text=True, cwd=out, env={**os.environ, **task.get("env", {})})
        import re

        url = re.search(r"http://\S+", web.stdout.readline() or "").group(0)
    goal = task["goal"].format(out=out, url=url) + hint
    cfg = {"mcpServers": {"desk": {"command": str(ROOT / SERVERS[tools]), "args": []}}}
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "ANTHROPIC_"))} | {"XDG_STATE_HOME": str(state or _state()), "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}
    cmd = ["claude", "-p", goal, "--model", model, "--output-format", "stream-json", "--verbose", "--strict-mcp-config", "--mcp-config", json.dumps(cfg),
           "--tools", "", "--allowedTools", "mcp__desk", "--setting-sources", "", "--no-session-persistence", *(["--effort", effort] if effort else [])]
    t0 = time.time()
    log = (keep or out) / f"{name}-{tools}{'-again' if again else ''}-{int(t0)}.jsonl"
    if rec := env.get("AGENT_DESK_RECORD"):
        env["AGENT_DESK_RECORD"] = str(Path(rec) / log.stem)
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
        "task": name, "again": again, "tools": tools, "model": model, "effort": effort, "pass": bool(ok), "check": why, "seconds": round(wall, 1), "calls": calls, "tool_seconds": round(tool_s, 1),
        "turns": final.get("num_turns"), "input_tokens": sum(u.get(k) or 0 for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")),
        "output_tokens": u.get("output_tokens"), "cost_usd": round(final.get("total_cost_usd") or 0, 3), "timed_out": wall >= limit, "log": str(log),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("tasks", nargs="+", choices=sorted(TASKS))
    ap.add_argument("--tools", default="desk", choices=sorted(SERVERS))
    ap.add_argument("--model", default="sonnet")
    ap.add_argument("--effort", choices=["low", "medium", "high"])
    ap.add_argument("--twice", action="store_true", help="each job, then the same job with other values by a new agent")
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
        for rs in ex.map(lambda t: (twice if a.twice else lambda *q: [run(*q)])(t, a.tools, a.model, a.limit, a.logs, a.effort), a.tasks):
            for r in rs:
                print(json.dumps(r), flush=True)
            rows += rs
    if a.out:
        old = json.loads(a.out.read_text()) if a.out.exists() else []
        a.out.write_text(json.dumps(old + rows, indent=1) + "\n")


if __name__ == "__main__":
    main()
