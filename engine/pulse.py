"""Whether the apps on a desk are doing anything right now, read from the kernel in well under a millisecond."""

from __future__ import annotations

import contextlib
import os
import time
from pathlib import Path
from typing import Callable, Iterable


class Pulse:
    """
    An app that has dealt with a click goes back to sleep. Its threads' run time says so at once, where watching the
    picture alone means waiting long enough to be sure that nothing else will come.
    """

    LIST = 0.8  # seconds until new processes are looked for: walking /proc is the slow part

    def __init__(self, roots: Callable[[], Iterable[int]]):
        self._roots = roots
        self._fds: dict[int, tuple[int, int]] = {}  # thread: its schedstat and its stat, kept open
        self._pids: dict[int, tuple[int, set[int]]] = {}  # process: (links to its task folder, threads)
        self._listed = 0.0
        self._last: tuple[float, dict[int, tuple[int, int]]] = (0.0, {})
        _room()

    def _list(self) -> None:
        """Every process of the apps, and every thread of those."""
        found: set[int] = set()
        todo = list(self._roots())
        while todo:
            pid = todo.pop()
            if pid in found or not self._threads(pid):
                continue
            found.add(pid)
            for t in self._pids[pid][1]:
                try:
                    todo += map(int, Path(f"/proc/{pid}/task/{t}/children").read_text().split())
                except (OSError, ValueError):
                    pass
        for pid in self._pids.keys() - found:
            self._drop(pid)
        self._listed = time.monotonic()

    def _threads(self, pid: int) -> bool:
        """Notes the threads of one process. False if it is gone."""
        try:
            links = os.stat(f"/proc/{pid}/task").st_nlink  # one more for each thread, so a new one shows here at once
            now = set(map(int, os.listdir(f"/proc/{pid}/task")))
        except OSError:
            self._drop(pid)
            return False
        for t in self._pids.get(pid, (0, set()))[1] - now:
            self._shut(t)
        for t in now - self._fds.keys():
            fds = []
            try:
                for f in ("schedstat", "stat"):
                    fds.append(os.open(f"/proc/{pid}/task/{t}/{f}", os.O_RDONLY | os.O_CLOEXEC))
                self._fds[t] = fds[0], fds[1]
            except OSError:
                for fd in fds:
                    os.close(fd)
        self._pids[pid] = links, now
        return True

    def _shut(self, tid: int) -> None:
        for fd in self._fds.pop(tid, ()):
            os.close(fd)

    def _drop(self, pid: int) -> None:
        for t in self._pids.pop(pid, (0, set()))[1]:
            self._shut(t)

    def read(self) -> tuple[float, dict[int, tuple[int, int]]]:
        """(when, {thread: (ns spent running, ns spent waiting for a free core)})"""
        if time.monotonic() - self._listed > self.LIST:
            self._list()
        else:
            for pid, (links, _) in list(self._pids.items()):
                try:
                    if os.stat(f"/proc/{pid}/task").st_nlink != links:
                        self._threads(pid)
                except OSError:
                    self._drop(pid)
        out = {}
        now = time.monotonic()
        for tid, (fd, _) in list(self._fds.items()):
            try:
                a, b, _ = os.pread(fd, 64, 0).split()
                out[tid] = int(a), int(b)
            except (OSError, ValueError):
                self._shut(tid)
        return now, out

    def start(self) -> None:
        self._last = self.read()

    def load(self, least: float = 0.012) -> float | None:
        """
        Cores wanted since the last answer: 0 asleep, 1 one thread flat out. None until `least` seconds have passed.
        Waiting for a free core counts: on an overloaded machine a working app gets only a small share.
        """
        if time.monotonic() - self._last[0] < least:
            return None
        t0, a = self._last
        t1, b = self._last = self.read()
        # A thread that was not there before started in between, and all it has done is new.
        return sum(sum(b[t]) - sum(a.get(t, (0, 0))) for t in b) / 1e9 / max(1e-4, t1 - t0)

    def queued(self) -> set[int]:
        """
        Threads at work or in line for it right now. A wait for a free core shows in the times above only once it is over,
        so on an overloaded machine an app that has yet to see a click looks asleep there. Nor does a wait for the disk
        show, and that is work too.
        """
        out = set()
        for t, (_, fd) in self._fds.items():
            with contextlib.suppress(OSError):
                if os.pread(fd, 512, 0).rpartition(b") ")[2][:1] in (b"R", b"D"):
                    out.add(t)
        return out

    def awake(self) -> bool:
        return bool(self.queued())

    @staticmethod
    def writers(file: Path, pids: Iterable[int]) -> list[int]:
        """Which of these processes have the file open to write to it."""
        want, found = os.stat(file), []
        for pid in pids:
            with contextlib.suppress(OSError), os.scandir(f"/proc/{pid}/fd") as fds:
                for fd in fds:
                    with contextlib.suppress(OSError, IndexError, ValueError):
                        s = fd.stat()
                        if (s.st_ino, s.st_dev) == (want.st_ino, want.st_dev) and int(Path(f"/proc/{pid}/fdinfo/{fd.name}").read_text().split("flags:")[1].split()[0], 8) & (os.O_WRONLY | os.O_RDWR):
                            found.append(pid)
                            break
        return found

    @staticmethod
    def spent(pids: Iterable[int]) -> float:
        """Seconds of processor time these processes have used so far."""
        ticks = 0
        for pid in pids:
            with contextlib.suppress(OSError, IndexError, ValueError):
                ticks += sum(map(int, Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[11:13]))
        return ticks / os.sysconf("SC_CLK_TCK")

    def disk(self) -> int:
        """Bytes the apps have read from disk so far."""
        n = 0
        for pid in self._pids:
            try:
                n += int(Path(f"/proc/{pid}/io").read_text().split("read_bytes:")[1].split()[0])
            except (OSError, IndexError, ValueError):
                pass
        return n

    def close(self) -> None:
        for pid in list(self._pids):
            self._drop(pid)


def _room() -> None:
    """A browser has 200 threads, each with two files open here. The usual limit of 1024 would do for two desks."""
    import resource

    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    want = 16384 if hard == resource.RLIM_INFINITY else min(16384, hard)
    if soft != resource.RLIM_INFINITY and soft < want:
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
        except (OSError, ValueError):
            pass
