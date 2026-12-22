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
from engine import screens, wl  # noqa: E402

TERM = next((t for t in ("foot", "kitty", "alacritty", "xterm") if shutil.which(t)), "")


@contextlib.contextmanager
def desk(name, **k):
    d = D.Desk(f"{name}-{os.getpid() % 9999}", **k)
    try:
        yield d
    finally:
        d.close()


def members(ns):
    """Every process on the machine that lives in this desk's PID namespace, whoever its parent is."""
    out = []
    for p in Path("/proc").iterdir():
        if p.name.isdigit() and wl.peer_ns(int(p.name)) == ns:
            try:
                out.append((int(p.name), (p / "comm").read_text().strip()))
            except OSError:
                pass
    return out


def born(pid):
    """When a process started; tells it from a later one with the same number."""
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        return None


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
d = Desk(sys.argv[2], profile="saved")
# An app that leaves the family on purpose: new session, parent gone, signals ignored, environment wiped.
open(d.rt / 'esc.sh', 'w').write("trap '' TERM HUP INT; exec sleep 600")
d.launch(sys.argv[3] + " sh -c 'setsid -f env -i /bin/sh " + str(d.rt / 'esc.sh') + "; sleep 600'")
print(d.screen.meta['ns'], d.screen.meta['keeper'], d.rt, flush=True)
time.sleep(600)
"""


def _owner(name):
    p = subprocess.Popen([sys.executable, "-c", OWNER, str(ROOT), name, TERM], stdout=subprocess.PIPE, text=True)
    ns, keeper_pid, rt = p.stdout.readline().split()
    assert until(lambda: any("sleep" in c for _, c in members(int(ns)))), "the escaped app never started"
    return p, int(ns), int(keeper_pid), Path(rt)


def owner_killed():
    """
    The session that opened a desk is SIGKILLed: everything on the desk goes, escaped daemons too, nothing else. Another
    session that wants the same name at that very moment gets it only once the old desk is completely gone.
    """
    name = f"orphan-{os.getpid() % 9999}"
    p, ns, _, rt = _owner(name)
    bystander = subprocess.Popen(["sleep", "60"])
    try:
        old = {pid: born(pid) for pid, _ in members(ns)}  # not the namespace's number: the kernel reuses it at once
        p.kill()
        left = _when_free(name, old)
        assert not left and not rt.exists(), f"still there: {left}, {rt.exists()}"
        with contextlib.closing(D.Desk(name, width=640, height=480, profile="saved")) as new:
            assert new.look().w == 640 and screens.find_desk(name)["id"] == new.screen.meta["id"]
        assert bystander.poll() is None
        return f"{len(old)} processes gone, and the name free again only after that"
    finally:
        p.kill()
        bystander.kill()
        shutil.rmtree(screens.STATE / "homes" / name, ignore_errors=True)


def _when_free(name, old):
    """Waits for the name, and says at once which of the old desk's processes are still there."""
    end = time.monotonic() + 10
    while True:
        try:
            _, fd = screens.reserve(name)
        except RuntimeError:
            assert time.monotonic() < end, "the name was never free again"
            continue
        left = [pid for pid, t0 in old.items() if born(pid) == t0 and _running(pid)]
        os.close(fd)
        return left


def _running(pid):
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] not in "ZX"
    except OSError:
        return False


def both_killed():
    """Owner and keeper are SIGKILLed together, so that nobody is left to close anything in order."""
    name = f"both-{os.getpid() % 9999}"
    p, ns, keeper_pid, rt = _owner(name)
    try:
        old = {pid: born(pid) for pid, _ in members(ns)}
        p.kill()
        os.kill(keeper_pid, signal.SIGKILL)
        left = _when_free(name, old)
        assert not left, f"the name was free while {left} still ran"
        with desk("after2", width=640, height=480):
            assert not rt.exists(), "the next desk should have removed the folder"
        return f"{len(old)} processes gone before the name was free"
    finally:
        p.kill()
        shutil.rmtree(screens.STATE / "homes" / name, ignore_errors=True)


def keeper_killed():
    """The keeper is SIGKILLed: the kernel ends the whole desk with it, at once, with nobody around to clean up."""
    name = f"nokeep-{os.getpid() % 9999}"
    p, ns, keeper_pid, rt = _owner(name)
    try:
        t = time.monotonic()
        os.kill(keeper_pid, signal.SIGKILL)
        assert until(lambda: not members(ns), 3), f"still alive: {members(ns)}"
        took = time.monotonic() - t
        p.kill()
        p.wait()
        with desk("after", width=640, height=480):
            assert not rt.exists(), "the next desk should have removed the folder"
        return f"everything gone in {took * 1000:.0f} ms"
    finally:
        p.kill()
        shutil.rmtree(screens.STATE / "homes" / name, ignore_errors=True)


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
            kill -0 {os.getpid()} 2>/dev/null && echo CAN-SIGNAL-HOST; ls -A {d.rt}/host-tmp; env | grep -c hunter2; env | grep -E '^(SSH_AUTH|SWAYSOCK|HYPRLAND|CLAUDE|.*TOKEN)' | grep -vE '{d.rt}/|^HYPRLAND_NO_|^HL_|^HYPRLAND_INSTANCE_SIGNATURE='; [ "$HYPRLAND_INSTANCE_SIGNATURE" != '{os.environ.get('HYPRLAND_INSTANCE_SIGNATURE') or 'none'}' ] || echo host; echo end; ls /dev | tr '\\n' ' '; echo; }} > {out}.tmp; mv {out}.tmp {out}; sleep 600"""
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
        devices = set(rows[6].split())
        assert "null" in devices and not devices & {"uinput", "input", "snd", "video0", "bus"}, devices
    return "no session sockets, no other desk, no secrets, no input, sound or camera devices"


def imposter():
    """The desk's socket is swapped for one that leads elsewhere: refused before a single byte is sent."""
    with desk("swap", width=640, height=480) as d, desk("real", width=640, height=480) as other:
        link = d.rt / "wayland-9"
        os.link(other.screen.wayland_socket, link)
        try:
            wl.WaylandDesk(link, allowed_root=d.rt, ns=d.screen.meta["ns"])
            raise AssertionError("connected to another desk")
        except wl.WaylandError as exc:
            assert "does not belong" in str(exc), exc
        # The same for the compositor's control socket, which could move or focus windows.
        d.screen._ipc, own = other.screen._ipc, d.screen._ipc
        try:
            assert d.screen.windows() == []
            try:
                d.screen.focus("1")
                raise AssertionError("controlled another desk")
            except (OSError, RuntimeError) as exc:
                assert "does not belong" in str(exc), exc
        finally:
            d.screen._ipc = own
    return "input and control sockets both refused, by the kernel's word on who answered"


def stalled():
    """The compositor freezes in the middle of a drag: reported, nothing stays pressed, the next batch works."""
    page = ("data:text/html,<body style='margin:0;height:100vh;font:20px sans-serif'><div id=a>ready</div><script>let k=new Set(),b=0;"
            "const s=e=>{b=e.buttons??b;a.textContent=b||e.shiftKey||k.size?'Still held '+b+(e.shiftKey?' shift ':' ')+[...k].join(' '):'All released'};"
            "onkeydown=e=>{k.add(e.key.toLowerCase());s(e)};onkeyup=e=>{k.delete(e.key.toLowerCase());s(e)};onmousedown=onmouseup=onmousemove=s</script>")
    with desk("stall", width=800, height=600) as d:
        d.launch(f"{_browser()} \"{page}\"")
        comp = next(p for p, c in members(d.screen.meta["ns"]) if c.lower() in ("sway", "hyprland"))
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
        r = d.do([{"click": [200, 200]}, {"wait": "All released"}])
        assert r["ok"], r
        # The link breaks while a button, Shift and a letter are down.
        d.wl.move(300, 300)
        try:
            with d.wl._gesture():
                d.wl._mods_down(("shift",))
                d.wl._key(30, True)
                d.wl.button("left", True)
                d.wl.move(310, 300)
                d.wl._roundtrip()
                assert until(lambda: any("held 1 shift" in ln["t"] for ln in d.text())), f"the page shows {[ln['t'] for ln in d.text()][-3:]}"
                d.wl._s.close()
                d.wl._frame()
        except wl.WaylandError:
            pass
        assert d.wl.broken
        r = d.do([{"move": [320, 320]}, {"move": [340, 320]}, {"wait": "All released"}])
        assert r["ok"] and not any("Still held" in ln["t"] for ln in d.text()), (r, [ln["t"] for ln in d.text()])
        return "reported, released, and usable again"


def _browser():
    return next(b for b in ("google-chrome-stable", "chromium", "brave") if shutil.which(b))


def server_exit():
    """The MCP server: end of input during an endless wait, and SIGTERM during an open, both end promptly and cleanly."""
    env = dict(os.environ)
    took = []
    for how in ("eof", "term", "close"):
        p = subprocess.Popen([sys.executable, str(ROOT / "bin/agent-desk-mcp")], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env)

        def ask(i, name, args):
            p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": name, "arguments": args}}) + "\n")
            p.stdin.flush()

        ask(1, "desk_open", {"app": TERM})
        if how != "term":
            p.stdout.readline()
            ask(2, "desk_do", {"steps": [{"wait_file": "/nonexistent/x", "timeout": 300}]})
            time.sleep(0.3)

        def folders():
            return [f.parent for f in screens.RT_ROOT.glob("*/keeper.json") if screens._read(f).get("name") == f"main-{p.pid % 0xFFFF:x}"]

        assert until(folders)  # for SIGTERM this is the middle of the open: the screen is starting, no desk exists yet
        rts = folders()
        t = time.monotonic()
        if how == "close":  # closing does not wait for the 300 s step
            ask(3, "desk_close", {})
            got = [json.loads(p.stdout.readline())["id"] for _ in range(2)]
            assert sorted(got) == [2, 3], got
        p.stdin.close() if how == "eof" else p.terminate()
        p.wait(14)
        assert rts and until(lambda: not any(r.exists() for r in rts)), (how, rts)
        took.append(f"{how} {time.monotonic() - t:.1f}s")
    return ", ".join(took)


CHECKS = [owner_killed, keeper_killed, both_killed, names, reach, imposter, stalled, server_exit]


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
