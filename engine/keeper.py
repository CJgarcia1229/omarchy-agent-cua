"""
Keeper: the one process that owns a desk's processes. Run as `python3 -I -S keeper.py <desk id> <spec.json>`.

It starts the desk's private bus and compositor and stays their parent for life. Being a "child subreaper", every
process an app leaves behind is handed to the keeper, however it was started, so teardown walks a real family tree
instead of trusting process ids written to a file earlier.

The session that opened the desk holds a file lock. The kernel drops that lock when the session ends for any reason,
SIGKILL included, and the keeper then closes the desk. No process id of the owner is ever polled.
"""

import ctypes
import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import time

PR_SET_PDEATHSIG, PR_SET_CHILD_SUBREAPER = 1, 36
WAKE = {signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGCHLD}


def stat_of(pid: int) -> tuple[int, str, str] | None:
    """(parent pid, start time, state). The start time tells a process from a later one with the same number."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            s = f.read().rsplit(")", 1)[1].split()
        return int(s[1]), s[19], s[0]
    except (OSError, IndexError, ValueError):
        return None


def descendants(root: int) -> dict[int, str]:
    """Every live process below `root`, as {pid: start time}."""
    table = {int(d): st for d in os.listdir("/proc") if d.isdigit() and (st := stat_of(int(d)))}
    kids: dict[int, list[int]] = {}
    for pid, (parent, _, _) in table.items():
        kids.setdefault(parent, []).append(pid)
    out, todo = {}, list(kids.get(root, []))
    while todo:
        p = todo.pop()
        if p not in out:
            out[p] = table[p][1]
            todo += kids.get(p, [])
    return out


def send(pid: int, started: str, sig: int) -> None:
    """Signal exactly this process, never one that took over its number."""
    try:
        fd = os.pidfd_open(pid)
    except OSError:
        return
    try:
        now = stat_of(pid)
        if now and now[1] == started:
            signal.pidfd_send_signal(fd, sig)
    except OSError:
        pass
    finally:
        os.close(fd)


def reap() -> set[int]:
    gone = set()
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return gone
        if not pid:
            return gone
        gone.add(pid)


def end_all() -> None:
    for sig, grace in ((signal.SIGTERM, 0.8), (signal.SIGKILL, 3.0)):
        told: set[tuple[int, str]] = set()
        end = time.monotonic() + grace
        while time.monotonic() < end:
            reap()
            left = descendants(os.getpid())
            if not left:
                return
            for p in left.items():
                if p not in told:
                    told.add(p)
                    send(*p, sig)
            time.sleep(0.01)


def main() -> int:
    desk_id, spec_path = sys.argv[1:3]
    with open(spec_path) as f:
        spec = json.load(f)
    if spec["id"] != desk_id:
        return 2
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0):
        return 3
    signal.pthread_sigmask(signal.SIG_BLOCK, WAKE)
    try:
        os.setsid()
    except OSError:
        pass
    rt = spec["rt"]
    env = dict(spec["env"])
    if "HL_EXEC_RULE_TOKEN" in os.environ:  # how the host compositor recognises the window it must keep hidden
        env["HL_EXEC_RULE_TOKEN"] = os.environ["HL_EXEC_RULE_TOKEN"]
    lock = os.open(spec["lock"], os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)

    def in_child() -> None:
        libc.prctl(PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0)  # never outlive the keeper itself
        signal.pthread_sigmask(signal.SIG_SETMASK, [])

    with open(os.path.join(rt, "screen.log"), "ab") as log:
        def start(cmd: list[str]) -> int:
            return subprocess.Popen(cmd, env=env, cwd=rt, stdin=subprocess.DEVNULL, stdout=log, stderr=log, preexec_fn=in_child).pid

        try:
            vital = {start(cmd) for cmd in spec["commands"]}
            tmp = os.path.join(rt, "keeper.tmp")
            with open(tmp, "w") as f:
                f.write(str(os.getpid()))
            os.rename(tmp, os.path.join(rt, "keeper.pid"))
            while True:
                got = signal.sigtimedwait(WAKE, 0.5)
                if got and got.si_signo != signal.SIGCHLD:
                    break
                if reap() & vital:
                    break
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break  # the session that opened this desk is gone
                except OSError:
                    pass
        finally:
            end_all()
            try:
                with open(spec["meta"]) as f:
                    mine = json.load(f).get("id") == desk_id
                if mine:
                    os.unlink(spec["meta"])
            except (OSError, ValueError):
                pass
            shutil.rmtree(rt, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
