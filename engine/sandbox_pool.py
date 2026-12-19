"""
Warm pool of pre-booted, idle Tier-2 sandboxes.

Booting a nested Hyprland sandbox costs 0.5-0.8 s of wall time and a burst of
CPU. The pool keeps `size` already-booted, empty sandboxes so that
`cua_sandbox_create` / `cua_launch_browser` can hand one out in tens of ms.

Design rules (each has a unit test in tests/launch_unit_tests.py):
  - Owned by one bridge process. Pooled sandboxes are destroyed on `close()`
    (bridge exit), on `stop-all`, on the idle timeout, and, if the owner dies
    without cleanup, by the next `list_sandboxes` prune (dead `owner_pid`).
  - `stop-all` revokes demand: a live bridge does not refill behind its back.
  - Lazy: nothing boots until a sandbox was first requested ("armed"), so a
    Tier-1-only agent never pays for a pool. After `idle_timeout_sec` without
    sandbox demand the pool disarms and drains.
  - Never competes with a live agent: refill only starts when no tool call is
    in flight, the last one finished `refill_idle_sec` ago, and machine load is
    below the cap. Boot is also refused when the global pooled-sandbox cap is
    reached (several bridges each running their own pool).
  - Handed-out sandboxes are clean: they never ran an app, and `adopt` checks
    that the compositor still has zero clients before it hands one out.
  - Pooled sandboxes are marked `pooled` in their meta and are excluded from
    the "active agents" lists in status and telemetry.

All environment access is injected, so the lifecycle is testable with fakes.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable


class _Entry:
    __slots__ = ("meta", "born")

    def __init__(self, meta: dict[str, Any], born: float):
        self.meta = meta
        self.born = born


class PoolStats:
    """Plain counters (no dataclass: it drags in `inspect`, ~6 ms of bridge startup)."""

    FIELDS = ("booted", "handed_out", "expired", "discarded_dead", "boot_failures", "skipped_busy", "skipped_load", "skipped_cap")

    def __init__(self) -> None:
        for f in self.FIELDS:
            setattr(self, f, 0)

    def as_dict(self) -> dict[str, int]:
        return {f: getattr(self, f) for f in self.FIELDS}


class WarmPool:
    def __init__(
        self,
        *,
        size: int,
        boot_fn: Callable[[], dict[str, Any]],
        destroy_fn: Callable[[dict[str, Any]], None],
        alive_fn: Callable[[dict[str, Any]], bool] = lambda _m: True,
        idle_timeout_sec: float = 300.0,
        refill_idle_sec: float = 1.0,
        load_ok_fn: Callable[[], bool] = lambda: True,
        capacity_ok_fn: Callable[[], bool] = lambda: True,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        revoked_fn: Callable[[float], bool] = lambda _armed_wall: False,
        tick_sec: float = 0.25,
    ):
        self.size = max(0, int(size))
        self._boot = boot_fn
        self._destroy = destroy_fn
        self._alive = alive_fn
        self.idle_timeout_sec = float(idle_timeout_sec)
        self.refill_idle_sec = float(refill_idle_sec)
        self._load_ok = load_ok_fn
        self._capacity_ok = capacity_ok_fn
        self._clock = clock
        self._wall = wall_clock
        self._revoked = revoked_fn  # True when a stop-all happened after the pool was last armed
        self._armed_wall = 0.0
        self._tick_sec = tick_sec

        self._lock = threading.RLock()
        self._ready: list[_Entry] = []
        self._booting = False
        self._boot_done = threading.Event()
        self._boot_done.set()
        self._armed_until = 0.0
        self._busy = 0
        self._last_end = clock()
        self._closed = False
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.stats = PoolStats()

    # ---- demand / activity signals -------------------------------------

    def arm(self) -> None:
        """Record sandbox demand; keeps the pool filled for the next idle_timeout."""
        with self._lock:
            self._armed_until = self._clock() + self.idle_timeout_sec
            self._armed_wall = self._wall()

    def begin_call(self) -> None:
        with self._lock:
            self._busy += 1

    def end_call(self) -> None:
        with self._lock:
            self._busy = max(0, self._busy - 1)
            self._last_end = self._clock()

    # ---- consumer side --------------------------------------------------

    def acquire(self, wait_sec: float = 0.0) -> dict[str, Any] | None:
        """Pop a ready sandbox (waiting up to `wait_sec` for one that is mid-boot)."""
        if self.size <= 0:
            return None
        self.arm()
        deadline = self._clock() + max(0.0, wait_sec)
        while True:
            with self._lock:
                while self._ready:
                    entry = self._ready.pop(0)
                    if self._alive(entry.meta):
                        self.stats.handed_out += 1
                        return entry.meta
                    self.stats.discarded_dead += 1
                    self._safe_destroy(entry.meta)
                booting = self._booting
            if not booting or self._clock() >= deadline:
                return None
            self._boot_done.wait(timeout=max(0.0, min(0.05, deadline - self._clock())))

    # ---- maintenance -----------------------------------------------------

    def tick(self) -> str:
        """One maintenance step. Returns what it did (for tests and logs)."""
        with self._lock:
            if self._closed or self.size <= 0:
                return "closed"
            now = self._clock()
            expired = [e for e in self._ready if now - e.born > self.idle_timeout_sec]
            if expired:
                self._ready = [e for e in self._ready if e not in expired]
        for e in expired:
            self.stats.expired += 1
            self._safe_destroy(e.meta)
        if expired:
            return "expired"
        with self._lock:
            now = self._clock()
            if now >= self._armed_until:
                return "disarmed"
            if self._revoked(self._armed_wall):
                # `stop-all` ran after the last sandbox demand: drain and stay empty until an agent asks again.
                self._armed_until = 0.0
                drained, self._ready = self._ready, []
            else:
                drained = None
                if self._booting or len(self._ready) >= self.size:
                    return "full"
                if self._busy > 0 or now - self._last_end < self.refill_idle_sec:
                    self.stats.skipped_busy += 1
                    return "busy"
        if drained is not None:
            for e in drained:
                self._safe_destroy(e.meta)
            return "revoked"
        if not self._load_ok():
            self.stats.skipped_load += 1
            return "load"
        if not self._capacity_ok():
            self.stats.skipped_cap += 1
            return "cap"
        with self._lock:
            if self._booting or self._closed:
                return "full"
            self._booting = True
            self._boot_done.clear()
        self._boot_one()
        return "booted"

    def _boot_one(self) -> None:
        meta: dict[str, Any] | None = None
        try:
            meta = self._boot()
        except Exception:
            self.stats.boot_failures += 1
        finally:
            discard = None
            with self._lock:
                self._booting = False
                if meta is not None:
                    if self._closed or self._revoked(self._armed_wall):
                        # closed, or a stop-all ran while this sandbox was still booting (it had no meta yet,
                        # so the sweep could not see it): it must not survive the stop-all.
                        discard = meta
                    else:
                        self._ready.append(_Entry(meta, self._clock()))
                        self.stats.booted += 1
                self._boot_done.set()
            if discard is not None:
                self._safe_destroy(discard)

    def _safe_destroy(self, meta: dict[str, Any]) -> None:
        try:
            self._destroy(meta)
        except Exception:
            pass

    # ---- lifecycle -------------------------------------------------------

    def start(self) -> None:
        if self.size <= 0 or self._thread is not None:
            return

        def loop() -> None:
            while not self._stop.wait(self._tick_sec):
                try:
                    self.tick()
                except Exception:
                    pass

        self._thread = threading.Thread(target=loop, name="sandbox-pool", daemon=True)
        self._thread.start()

    def close(self, join_sec: float = 8.0) -> int:
        """Destroy every pooled sandbox, including one still booting. Returns how many."""
        with self._lock:
            self._closed = True
        self._stop.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=join_sec)
        self._boot_done.wait(timeout=join_sec)
        with self._lock:
            entries, self._ready = self._ready, []
        for e in entries:
            self._safe_destroy(e.meta)
        return len(entries)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "size": self.size,
                "ready": len(self._ready),
                "booting": bool(self._booting),
                "armed": self._clock() < self._armed_until,
                "ready_names": [e.meta.get("name") for e in self._ready],
                "stats": self.stats.as_dict(),
            }
