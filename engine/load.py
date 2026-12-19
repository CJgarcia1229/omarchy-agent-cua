"""
Machine-load awareness for timeouts.

Fixed millisecond budgets that are right on an idle machine are too short when
eight agents share eight cores: an AT-SPI read, a frame capture or a settle poll
simply takes longer, and a timeout then reads as "empty" or "unchanged". This
module turns the 1-minute load average into a multiplier (1.0 when the machine
has headroom, up to 4.0 when it is badly oversubscribed) that budgets are
scaled by. Waiting longer under load never changes what the loop does when
nothing is wrong, so it cannot weaken a check; it only stops false negatives.
"""

from __future__ import annotations

import os
import time

_CACHE: tuple[float, float] = (0.0, 1.0)
_TTL_SEC = 1.0
MAX_SCALE = 4.0


def load_ratio() -> float:
    try:
        return os.getloadavg()[0] / float(os.cpu_count() or 1)
    except OSError:
        return 0.0


def scale_for_ratio(ratio: float) -> float:
    """1.0 up to 0.75 load per core, then +2x per extra core of load, capped."""
    if ratio <= 0.75:
        return 1.0
    return min(MAX_SCALE, 1.0 + (ratio - 0.75) * 2.0)


_SAMPLER: CpuSampler | None = None


def load_scale() -> float:
    """Multiplier for waits. The 1-minute average says how oversubscribed we are, but it lags for
    minutes after a burst, so it only counts while the CPU is busy right now."""
    global _CACHE, _SAMPLER
    now = time.monotonic()
    if now - _CACHE[0] < _TTL_SEC:
        return _CACHE[1]
    if _SAMPLER is None:
        _SAMPLER = CpuSampler()
    val = scale_for_ratio(load_ratio()) if _SAMPLER.busy() >= 0.7 else 1.0
    _CACHE = (now, val)
    return val


class CpuSampler:
    """Instantaneous machine CPU busy fraction from /proc/stat deltas (the 1-minute load average lags for minutes)."""

    def __init__(self, min_window_sec: float = 0.4):
        self.min_window = min_window_sec
        self._last: tuple[float, int, int] | None = None
        self._value = 0.0

    @staticmethod
    def _read() -> tuple[int, int] | None:
        try:
            with open("/proc/stat", encoding="utf-8") as fh:
                parts = fh.readline().split()[1:]
            vals = [int(v) for v in parts[:8]]
        except (OSError, ValueError):
            return None
        idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
        return sum(vals), idle

    def busy(self) -> float:
        cur = self._read()
        now = time.monotonic()
        if cur is None:
            return self._value
        if self._last is None:
            self._last = (now, cur[0], cur[1])
            return self._value
        t0, tot0, idle0 = self._last
        if now - t0 < self.min_window:
            return self._value
        dt, di = cur[0] - tot0, cur[1] - idle0
        self._value = max(0.0, min(1.0, 1.0 - di / dt)) if dt > 0 else self._value
        self._last = (now, cur[0], cur[1])
        return self._value


def scaled_ms(base_ms: int | float, *, cap_ms: int | None = None) -> int:
    v = int(round(float(base_ms) * load_scale()))
    return min(v, cap_ms) if cap_ms else v
