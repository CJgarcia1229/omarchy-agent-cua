#!/usr/bin/env python3
"""
What must hold when things go wrong, checked on real desks: who gets killed, what an app can reach, what stays pressed.
Opens its own private desks and nothing else. Run: python3 tests/desk_safety.py [name ...]
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from engine import desk as D  # noqa: E402
from engine import keeper, screens, wl  # noqa: E402

TERM = next((t for t in ("foot", "kitty", "alacritty", "xterm") if shutil.which(t)), "")


@contextlib.contextmanager
def desk(name, **k):
    d = D.Desk(f"{name}-{os.getpid() % 9999}", **k)
    try:
        yield d
    finally:
        d.close()


def tagged(desk_id):
    """Every process on the machine that belongs to this desk, whoever its parent is."""
    out, tag = [], f"AGENT_DESK_ID={desk_id}".encode()
    for p in Path("/proc").iterdir():
        try:
            if p.name.isdigit() and tag in (p / "environ").read_bytes().split(b"\0"):
                out.append(f"{p.name} {(p / 'comm').read_text().strip()}")
        except OSError:
            pass
    return out


def until(cond, limit=8.0):
    end = time.monotonic() + limit
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.05)
    return bool(cond())


OWNER = """
import sys, time
sys.path.insert(0, sys.argv[1])
from engine.desk import Desk
d = Desk(sys.argv[2])
# An app that leaves the family on purpose: new session, parent gone, signals ignored.
open(d.rt / 'esc.sh', 'w').write("trap '' TERM HUP INT; exec sleep 600")
d.launch(sys.argv[3] + " sh -c 'setsid -f sh " + str(d.rt / 'esc.sh') + "; sleep 600'")
print(d.screen.meta['id'], d.screen.meta['keeper'], d.rt, flush=True)
time.sleep(600)
"""


def owner_killed():
    """The session that opened a desk is SIGKILLed: everything on the desk goes, escaped daemons too, nothing else."""
    name = f"orphan-{os.getpid() % 9999}"
    p = subprocess.Popen([sys.executable, "-c", OWNER, str(ROOT), name, TERM], stdout=subprocess.PIPE, text=True)
    bystander = subprocess.Popen(["sleep", "60"])
    try:
        desk_id, _, rt = p.stdout.readline().split()
        assert until(lambda: any("sleep" in t for t in tagged(desk_id))), "the escaped app never started"
        n = len(tagged(desk_id))
        p.kill()
        p.wait()
        t = time.monotonic()
        assert until(lambda: not tagged(desk_id)), f"still alive: {tagged(desk_id)}"
        assert until(lambda: not Path(rt).exists() and not screens.find_desk(name)), "files left behind"
        assert bystander.poll() is None
        return f"{n} processes gone {time.monotonic() - t:.1f}s after the kill"
    finally:
        p.kill()
        bystander.kill()


def keeper_killed():
    """Even the keeper is SIGKILLed: the screen dies with it and the next desk clears the rest."""
    d = D.Desk(f"nokeep-{os.getpid() % 9999}")
    d.launch(f"{TERM} sh -c 'setsid -f sleep 600; sleep 600'")
    desk_id, rt = d.screen.meta["id"], d.rt
    os.kill(d.screen.meta["keeper"], signal.SIGKILL)
    d.close()
    with desk("after"):
        assert until(lambda: not tagged(desk_id), 3), f"still alive: {tagged(desk_id)}"
        assert not rt.exists()
    return "the next desk cleaned up"


def names():
    """Two sessions want one name: one gets it. An old handle can never close the desk that has the name now."""
    name = f"same-{os.getpid() % 9999}"
    got, no = [], []

    def grab():
        try:
            got.append(D.Desk(name, width=640, height=480))
        except RuntimeError as exc:
            no.append(str(exc))

    ts = [threading.Thread(target=grab) for _ in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(got) == 1 and len(no) == 3 and "in use" in no[0], (len(got), no)
    old = got[0]
    old_meta = dict(old.screen.meta)
    old.close()
    with contextlib.closing(D.Desk(name, width=640, height=480)) as new:
        old.close()
        old.screen.close()
        assert screens.stop(old_meta)
        time.sleep(0.8)
        assert new.look().w == 640 and screens.find_desk(name)["id"] == new.screen.meta["id"]
    return "1 of 4 got it, and the old handle left the new desk alone"


def reach():
    """What an app on a desk can see of the user's session."""
    os.environ["DATABASE_URL"] = "postgres://user:hunter2@db/prod"
    os.environ["MY_SERVICE_KEY"] = "hunter2"
    with desk("reach") as d:
        out = d.rt / "home" / "out"
        (d.rt / "probe.sh").write_text(
            f"""{{ for p in /run/user/{os.getuid()} /run/dbus /tmp/.X11-unix {screens.RT_ROOT}; do echo "$p: $(ls -A $p 2>/dev/null | tr '\\n' ' ')"; done
            env | grep -c hunter2; env | grep -E '^(SSH_AUTH|SWAYSOCK|HYPRLAND|CLAUDE|.*TOKEN)' | grep -vE '{d.rt}/|^HYPRLAND_NO_|^HL_|^HYPRLAND_INSTANCE_SIGNATURE='; [ "$HYPRLAND_INSTANCE_SIGNATURE" != '{os.environ.get('HYPRLAND_INSTANCE_SIGNATURE') or 'none'}' ] || echo host; echo end; }} > {out}.tmp; mv {out}.tmp {out}; sleep 600"""
        )
        with desk("other", width=640, height=480):
            d.launch(f"{TERM} sh {d.rt}/probe.sh")
            assert until(out.exists), "the probe did not run"
        rows = out.read_text().splitlines()
        seen = dict(r.split(": ", 1) if ": " in r else (r.rstrip(":"), "") for r in rows[:4])
        assert not seen[f"/run/user/{os.getuid()}"].strip() and not seen["/run/dbus"].strip(), rows
        assert seen["/tmp/.X11-unix"].split() == [f"X{d.screen.display[1:]}"], rows
        assert seen[str(screens.RT_ROOT)].split() == [d.rt.name], rows
        assert rows[4] == "0" and rows[5] == "end", rows
    return "no session sockets, no other desk, no secrets"


def imposter():
    """The desk's socket is swapped for one that leads elsewhere: refused before a single byte is sent."""
    with desk("swap", width=640, height=480) as d:
        with desk("real", width=640, height=480) as other:
            link = d.rt / "wayland-9"
            os.link(other.screen.wayland_socket, link) if os.stat(other.rt).st_dev == os.stat(d.rt).st_dev else None
            try:
                wl.WaylandDesk(link, allowed_root=d.rt, keeper=d.screen.meta["keeper"])
                raise AssertionError("connected to another desk")
            except wl.WaylandError as exc:
                assert "does not belong" in str(exc), exc
    return "refused by the kernel's word on who answered"


def stalled():
    """The compositor freezes in the middle of a drag: reported, nothing stays pressed, the next batch works."""
    page = "data:text/html,<body style='margin:0;height:100vh;font:20px sans-serif'>up<script>let n=0;onmousedown=()=>{n++;t()};onmouseup=()=>{n--;t()};onkeydown=e=>{document.title+=e.key};function t(){document.body.textContent=n?'button held':'all released'}</script>"
    with desk("stall", width=800, height=600) as d:
        d.launch(f"{_browser()} \"{page}\"")
        comp = next(p for p, _ in keeper.descendants(d.screen.meta["keeper"]).items() if "sway" in Path(f"/proc/{p}/comm").read_text().lower() or "hypr" in Path(f"/proc/{p}/comm").read_text().lower())
        d.wl._s.settimeout(1)
        real = d.wl._roundtrip
        calls = []

        def freeze(*a):
            calls.append(1)
            os.kill(comp, signal.SIGSTOP)
            threading.Timer(6.5, lambda: os.kill(comp, signal.SIGCONT)).start()
            return real(*a)

        d.wl._roundtrip = freeze
        r = d.do([{"drag": [[100, 300], [400, 400]]}])
        assert not r["ok"] and "cut off" in r["error"], r
        r = d.do([{"click": [200, 200]}, {"wait": "all released"}])
        assert r["ok"], r
        return r["notes"][-1]


def _browser():
    return next(b for b in ("google-chrome-stable", "chromium", "brave") if shutil.which(b))


def server_exit():
    """The MCP server: end of input during an endless wait, and SIGTERM during an open, both end promptly and cleanly."""
    env = {**os.environ, "AGENT_DESK_DRAIN": "1"}
    took = []
    for how in ("eof", "term"):
        p = subprocess.Popen([sys.executable, str(ROOT / "bin/agent-desk-mcp")], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env)

        def ask(i, name, args):
            p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": name, "arguments": args}}) + "\n")
            p.stdin.flush()

        ask(1, "desk_open", {"app": TERM})
        if how == "eof":
            p.stdout.readline()
            ask(2, "desk_do", {"steps": [{"wait_file": "/nonexistent/x", "timeout": 300}]})
            time.sleep(0.3)

        def specs():
            return [s["id"] for f in screens.RT_ROOT.glob("*/keeper.json") if (s := screens._read(f)) and s["lock"].endswith(f"main-{p.pid % 0xFFFF:x}.lock")]

        assert until(specs)  # for SIGTERM this is the middle of the open: the screen is starting, no desk exists yet
        ids = specs()
        t = time.monotonic()
        p.stdin.close() if how == "eof" else p.terminate()
        p.wait(12)
        assert ids and until(lambda: not any(tagged(i) for i in ids)), (how, ids)
        took.append(f"{how} {time.monotonic() - t:.1f}s")
    return ", ".join(took)


CHECKS = [owner_killed, keeper_killed, names, reach, imposter, stalled, server_exit]


def main():
    pick = [c for c in CHECKS if c.__name__ in sys.argv[1:]] or CHECKS
    if len(pick) > 1:  # each check in its own process, so they can run side by side
        from concurrent.futures import ThreadPoolExecutor

        def one(c):
            r = subprocess.run([sys.executable, __file__, c.__name__], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            print(r.stdout.rstrip(), flush=True)
            return r.returncode != 0

        with ThreadPoolExecutor(3) as ex:
            bad = sum(ex.map(one, pick))
        print(f"{len(pick) - bad}/{len(pick)} passed")
        return bool(bad)
    c = pick[0]
    t = time.monotonic()
    try:
        print(f"ok   {c.__name__}: {c()}  [{time.monotonic() - t:.1f}s]")
        return 0
    except Exception as exc:
        import traceback

        traceback.print_exc()
        print(f"FAIL {c.__name__}: {exc}")
        return 1


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    os._exit(int(code))
