"""
Keeper: owns a desk's processes. Run as `python3 -I -S keeper.py <desk id> <spec.json>`.

Everything on a desk, compositor included, lives in one PID namespace. The kernel does the bookkeeping: whatever an app
starts, detaches or abandons stays in there, nothing in there can see or signal a process of the user's, and when the
namespace's first process goes, all of it goes. No process is ever looked up by number or name in order to kill it.

  owner (MCP server) == socket ==> keeper outside == pipe ==> keeper inside (PID 1) --> bus, compositor, apps

The socket carries two things. It is the owner's lifeline: the kernel closes it when the owner ends for any reason,
SIGKILL included, and the keeper closes the desk. And it hands the keeper the lock on the desk's name, so that the name
stays taken until the last file is gone. If the keeper itself is killed, the kernel ends the namespace with it, and whoever
takes the name next waits for PID 1, noted in the lock file, which the kernel lets go only after everyone else.
"""

import json
import os
import select
import shutil
import signal
import socket
import subprocess
import sys
import time


def _own_names() -> bool:
    """
    From here on, this process and all it starts reach no abstract socket made outside of this desk. Those are names on
    the machine's network, not files, so hiding folders does not hide them, and X programs try one before any file: with
    two desks open, an app could put its window on the other one, or on the user's own X server. Needs Linux 6.12 with
    Landlock switched on. Says whether it worked, and the owner passes that on.
    """
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    if libc.syscall(444, None, ctypes.c_size_t(0), 1) < 6:  # landlock_create_ruleset, asked for its version
        return False
    rules = (ctypes.c_uint64 * 3)(0, 0, 1)  # no rule about files or ports, scoped to our own abstract sockets
    fd = libc.syscall(444, rules, ctypes.c_size_t(24), 0)
    if fd < 0:
        return False
    libc.prctl(38, 1, 0, 0, 0)  # no new privileges, which bubblewrap has already set
    done = libc.syscall(446, fd, 0) == 0
    os.close(fd)
    return done


def inside(spec: dict) -> None:
    """PID 1 of the desk. Returning ends every process on it."""
    try:
        walled = _own_names()
    except (OSError, AttributeError, ImportError):
        walled = False
    with open(os.path.join(spec["rt"], "walled"), "w") as f:
        f.write("yes" if walled else "no")
    with open(os.path.join(spec["rt"], "screen.log"), "ab") as log:
        # Kept until the end: a dropped Popen may collect its own child, and reap() would never hear of it.
        vital = {p.pid: p for p in [subprocess.Popen(cmd, env=spec["env"], cwd=spec["rt"], stdin=subprocess.DEVNULL, stdout=log, stderr=log) for cmd in spec["commands"]]}

    def reap() -> set[int] | None:
        """Processes that ended, or None once there is nobody left. Orphans become children of PID 1."""
        gone = set()
        while True:
            try:
                pid, _ = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                return None
            if not pid:
                return gone
            gone.add(pid)

    while not select.select([0], [], [], 0.2)[0]:
        gone = reap()
        if gone is None or gone & vital.keys():
            return
    try:
        os.kill(-1, signal.SIGTERM)  # in a PID namespace "everyone" means everyone on this desk
    except ProcessLookupError:
        return
    end = time.monotonic() + 0.8
    while reap() is not None and time.monotonic() < end:
        time.sleep(0.01)


def outside(spec: dict, spec_path: str) -> None:
    rt = spec["rt"]
    owner = socket.socket(socket.AF_UNIX)
    owner.settimeout(10)
    lock = ()
    try:
        owner.connect(os.path.join(rt, "owner.sock"))
        _, lock, _, _ = socket.recv_fds(owner, 16, 2)  # the name's and the folder's, held until this process ends
        if lock:
            _run(spec, spec_path, owner, lock[0])
    except OSError:
        pass  # the owner is already gone
    finally:
        try:
            with open(spec["meta"]) as f:
                mine = json.load(f).get("id") == spec["id"]
            if mine:
                os.unlink(spec["meta"])
        except (OSError, ValueError):
            pass
        shutil.rmtree(rt, ignore_errors=True)
        for fd in lock:
            os.close(fd)
        owner.close()  # last: this tells the owner that the desk is gone and its name is free


def _run(spec: dict, spec_path: str, owner: socket.socket, lock: int) -> None:
    wake_r, wake_w = os.pipe()
    os.set_blocking(wake_w, False)
    signal.set_wakeup_fd(wake_w)
    asked: list[int] = []
    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(s, lambda n, _f: asked.append(n))
    signal.signal(signal.SIGCHLD, lambda *_: None)

    info_r, info_w = os.pipe()
    life_r, life_w = os.pipe()
    env = dict(spec["env"])
    if "HL_EXEC_RULE_TOKEN" in os.environ:  # how the host compositor recognises the window it must keep hidden
        env["HL_EXEC_RULE_TOKEN"] = os.environ["HL_EXEC_RULE_TOKEN"]
        spec["env"] = env
        with open(spec_path, "w") as f:
            json.dump(spec, f)
    log = open(os.path.join(spec["rt"], "screen.log"), "ab")
    box = subprocess.Popen(["bwrap", "--info-fd", str(info_w), *spec["box"], "--", *spec["inside"]], stdin=life_r, stdout=subprocess.DEVNULL, stderr=log, env=env, pass_fds=(info_w,))
    os.close(info_w)
    os.close(life_r)
    first, info, end = -1, b"", time.monotonic() + 15
    try:
        # From the first moment on, the owner leaving or a signal ends this, also while bubblewrap is still starting.
        while not asked and (box.poll() is None or first < 0):
            starting = first < 0
            ready = select.select([owner, wake_r, *([info_r] if starting else [])], [], [], max(0.0, end - time.monotonic()) if starting else None)[0]
            if wake_r in ready:
                os.read(wake_r, 512)
            if owner in ready or not ready:
                break  # it said stop, or it is gone, or this takes too long
            if starting and info_r in ready:
                chunk = os.read(info_r, 4096)
                info += chunk
                try:
                    pid = json.loads(info)["child-pid"]
                except (ValueError, KeyError):
                    if chunk:
                        continue
                    break  # bubblewrap gave up; its reason is in screen.log
                first = os.pidfd_open(pid)
                with open(f"/proc/{pid}/stat") as f:
                    os.pwrite(lock, f"{pid} {f.read().rsplit(')', 1)[1].split()[19]}\n".encode().ljust(64), 0)
                owner.sendall(json.dumps({"ns": os.stat(f"/proc/{pid}/ns/pid").st_ino}).encode() + b"\n")
    finally:
        os.close(life_w)  # PID 1 now asks everyone to leave
        os.close(info_r)
        if first >= 0 and not select.select([first], [], [], 2.0)[0]:
            box.kill()  # our own child, not yet waited for, so the number is still its own
            select.select([first], [], [], 5.0)
        if box.poll() is None:
            box.kill()
        box.wait()


def main() -> int:
    desk_id, spec_path = sys.argv[1:3]
    try:
        with open(spec_path) as f:
            spec = json.load(f)
    except (OSError, ValueError):
        return 1
    if spec["id"] != desk_id:
        return 2
    if sys.argv[3:] == ["inside"]:
        inside(spec)
    else:
        try:
            os.setsid()
        except OSError:
            pass
        outside(spec, spec_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
