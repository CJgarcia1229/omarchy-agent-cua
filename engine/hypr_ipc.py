"""
Direct Hyprland IPC client (request socket), replacing per-call `hyprctl` spawns.

One request is one connection: write the command, read until EOF. A round trip
costs well under a millisecond, where spawning `hyprctl` costs 4-16 ms of fork,
exec and dynamic linking. Used for window polling, dispatching launches and
sandbox bring-up, for both the main compositor and nested sandbox compositors.

Everything here is best effort: callers fall back to `hyprctl` when the socket
is unreachable (`HyprIPCError`).
"""

from __future__ import annotations

import errno
import json
import os
import select
import socket
import struct
import time
from pathlib import Path
from typing import Any


class HyprIPCError(RuntimeError):
    """`sent` is True when the command may already have reached the compositor (so it may have run)."""

    sent: bool = False


def socket_path(runtime_dir: str | os.PathLike[str], signature: str) -> str:
    return str(Path(runtime_dir) / "hypr" / str(signature) / ".socket.sock")


def main_socket_path(env: dict[str, str] | None = None) -> str:
    e = env if env is not None else os.environ
    rt = e.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    sig = e.get("HYPRLAND_INSTANCE_SIGNATURE") or ""
    if not sig:
        raise HyprIPCError("HYPRLAND_INSTANCE_SIGNATURE is not set")
    return socket_path(rt, sig)


def sandbox_socket_path(meta: dict[str, Any]) -> str:
    return socket_path(meta["runtime_dir"], meta["hypr_sig"])


def check_peer(s: socket.socket, ns: int) -> None:
    """Raises unless the process at the other end lives in PID namespace `ns`, i.e. on that desk. 0 skips the check."""
    if not ns:
        return
    pid = struct.unpack("3i", s.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[0]
    try:
        fd = s.getsockopt(socket.SOL_SOCKET, 77)  # SO_PEERPIDFD: this very process, however its number is reused
    except OSError as exc:
        if exc.errno != errno.ENOPROTOOPT:
            raise OSError("the process behind the socket has ended") from exc
        fd = os.pidfd_open(pid)  # before Linux 6.5
    try:
        there = os.stat(f"/proc/{pid}/ns/pid").st_ino
        if select.select([fd], [], [], 0)[0]:
            raise OSError("the process behind the socket has ended")  # the number may be someone else's by now
    finally:
        os.close(fd)
    if there != ns:
        raise OSError(f"process {pid} behind the socket does not belong to this desk")


def request(path: str, command: str, timeout: float = 3.0, ns: int = 0) -> str:
    """Send one raw IPC command and return the full reply text."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sent = False
    try:
        s.settimeout(timeout)
        s.connect(path)
        check_peer(s, ns)
        s.sendall(command.encode("utf-8"))
        sent = True
        chunks: list[bytes] = []
        while True:
            data = s.recv(262144)
            if not data:
                break
            chunks.append(data)
        return b"".join(chunks).decode("utf-8", errors="replace")
    except OSError as exc:
        err = HyprIPCError(f"hypr ipc {command.split(' ', 1)[0]} failed: {exc}")
        err.sent = sent
        raise err from exc
    finally:
        s.close()


def request_json(path: str, what: str, timeout: float = 3.0, ns: int = 0) -> Any:
    """`j/<what>` query, e.g. `clients` or `monitors`."""
    text = request(path, f"j/{what}", timeout, ns)
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise HyprIPCError(f"hypr ipc {what}: bad JSON ({text[:80]!r})") from exc


def dispatch(path: str, lua_dispatcher: str, timeout: float = 3.0, ns: int = 0) -> str:
    """Run a Lua dispatcher expression such as `hl.dsp.exec_cmd("exec foo")`."""
    out = request(path, f"dispatch {lua_dispatcher}", timeout, ns).strip()
    if out != "ok":
        raise HyprIPCError(f"hypr ipc dispatch rejected: {out[:160]}")
    return out


def eval_lua(path: str, code: str, timeout: float = 3.0) -> str:
    out = request(path, f"eval {code}", timeout).strip()
    if out != "ok":
        raise HyprIPCError(f"hypr ipc eval rejected: {out[:160]}")
    return out


def wait_ready(path: str, deadline_s: float, interval_s: float = 0.004, ns: int = 0) -> bool:
    """Wait until the request socket accepts connections and answers a query."""
    end = time.monotonic() + deadline_s
    while time.monotonic() < end:
        if os.path.exists(path):
            try:
                if request(path, "version", timeout=1.0, ns=ns):
                    return True
            except HyprIPCError:
                pass
        time.sleep(interval_s)
    return False
