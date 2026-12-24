"""Waiting for a file handle. `select` fails for numbers above 1024, and watching a few browsers takes that many."""

from __future__ import annotations

import math
import select
from typing import Any


def ready(fd: Any, timeout: float) -> bool:
    """Whether there is something to read, or the other end has gone, within this many seconds."""
    p = select.poll()
    p.register(fd, select.POLLIN)
    return bool(p.poll(max(0, math.ceil(timeout * 1000))))
