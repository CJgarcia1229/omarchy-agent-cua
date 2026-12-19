"""
Cross-process bounded concurrency gate.

Each agent talks to its own bridge process, so an in-process semaphore cannot
bound the machine-wide load. This gate uses N lock files under the state dir;
holding a slot is holding an exclusive `flock` on one of them. The kernel drops
the lock when the holder dies, so a crashed agent can never leak a slot.

Callers queue (poll with a short sleep) until a slot frees or `timeout` passes;
on timeout they get `GateTimeout` so the tool can refuse cleanly instead of
failing half way through.
"""

from __future__ import annotations

import fcntl
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .config import STATE_DIR

GATE_DIR = STATE_DIR / "gate"


class GateTimeout(RuntimeError):
    def __init__(self, name: str, waited_ms: int, slots: int):
        super().__init__(f"gate '{name}' is full ({slots} slots busy); waited {waited_ms} ms")
        self.name = name
        self.waited_ms = waited_ms
        self.slots = slots


class FileGate:
    def __init__(self, name: str, slots: int, directory: Path | None = None, poll_sec: float = 0.02):
        self.name = name
        self.slots = max(1, int(slots))
        self.dir = Path(directory) if directory else GATE_DIR
        self.poll_sec = poll_sec

    def _try_slot(self, idx: int) -> int | None:
        path = self.dir / f"{self.name}.{idx}.lock"
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except OSError:
            os.close(fd)
            return None

    def try_acquire(self) -> int | None:
        self.dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        for idx in range(self.slots):
            fd = self._try_slot(idx)
            if fd is not None:
                return fd
        return None

    def _held_inodes(self) -> set[tuple[int, int, int]] | None:
        """(major, minor, inode) of every file with a held flock, from /proc/locks; None if unreadable."""
        try:
            text = Path("/proc/locks").read_text(encoding="utf-8")
        except OSError:
            return None
        held: set[tuple[int, int, int]] = set()
        for line in text.splitlines():
            parts = line.split()
            if "FLOCK" not in parts:
                continue
            for tok in parts:
                fields = tok.split(":")
                if len(fields) == 3 and all(fields):
                    try:
                        held.add((int(fields[0], 16), int(fields[1], 16), int(fields[2])))
                    except ValueError:
                        continue
                    break
        return held

    def busy_slots(self) -> int:
        """
        How many slots are currently held (for status output). It must not take a slot's lock, even briefly:
        a concurrent `try_acquire` would see the probe as a holder and refuse a free slot. So read the kernel's
        lock table; only when that is unavailable fall back to a short non-blocking probe.
        """
        self.dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        held_set = self._held_inodes()
        if held_set is not None:
            held = 0
            for idx in range(self.slots):
                try:
                    st = (self.dir / f"{self.name}.{idx}.lock").stat()
                except OSError:
                    continue  # never created: nobody holds it
                if (os.major(st.st_dev), os.minor(st.st_dev), st.st_ino) in held_set:
                    held += 1
            return held
        held = 0
        for idx in range(self.slots):
            fd = self._try_slot(idx)
            if fd is None:
                held += 1
            else:
                os.close(fd)
        return held

    @contextmanager
    def slot(self, timeout: float | None = 60.0, *, wait: bool = True) -> Iterator[int]:
        """Hold a slot for the duration of the block; yields the milliseconds spent queued."""
        t0 = time.monotonic()
        fd = self.try_acquire()
        while fd is None:
            waited = time.monotonic() - t0
            if not wait or (timeout is not None and waited >= timeout):
                raise GateTimeout(self.name, int(waited * 1000), self.slots)
            time.sleep(self.poll_sec)
            fd = self.try_acquire()
        try:
            yield int((time.monotonic() - t0) * 1000)
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
