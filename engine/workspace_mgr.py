"""
Isolated multi-agent workspace & Tier-2 GPU nested Hyprland sandbox manager
for Omarchy Linux + Hyprland + cua-driver.

Architecture:
  - Tier 1 (Silent Named Workspaces): Launches apps on Hyprland named workspaces
    (`name:cua-<slot> silent`) using Hyprland Lua dispatch (`hl.dsp.exec_cmd`).
    Named workspaces get negative IDs so Omarchy's top bar skips them and they
    never collide with physical monitor workspace blocks or steal focus/cursor.
  - Tier 2 (Private GPU Nested Hyprland Sandboxes): Boots an isolated nested
    Hyprland compositor on `HEADLESS-1` (60Hz offscreen rendering) with its own
    D-Bus session, AT-SPI bus, XWayland server, and private Wayland + X11
    cua-driver daemons. Unlocks 100% toolkit coverage (Qt6 typing, Electron,
    Chromium, XWayland, right-click) and unlimited parallel agents.
"""

from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .config import (
    CACHE_DIR,
    STATE_DIR,
    ConfigSecurityError,
    load_config,
    sanitize_slug,
)
from . import hypr_ipc
from .decision_models import DecisionRouter
from .gate import FileGate, GateTimeout
from .load import CpuSampler, load_scale
from .sandbox_pool import WarmPool
from .telemetry import update_runtime_snapshot

CUA_BIN = shutil.which("cua-driver") or "/usr/bin/cua-driver"
PLUGIN_SO = "/usr/lib/cua/hyprland/cua-hyprland-plugin.so"
MAIN_SOCKET = Path.home() / ".cache/cua-driver/cua-driver.sock"
SANDBOX_STATE_DIR = STATE_DIR / "sandboxes"
# Short user-scoped runtime root (<=24 chars) to stay under sockaddr_un 107B limit
SB_RT_ROOT = Path(f"/tmp/c{os.getuid()}")


def lua_quote(s: str) -> str:
    escaped = (
        s.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "")
    )
    return f'"{escaped}"'


def pid_alive(pid: int | None) -> bool:
    if not pid or int(pid) <= 0:
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def hydrate_desktop_env() -> None:
    """Populate Hyprland/Wayland env when invoked from headless systemd/MCP contexts."""
    rt = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    os.environ.setdefault("XDG_RUNTIME_DIR", rt)
    if not os.environ.get("WAYLAND_DISPLAY"):
        wls = sorted(p for p in glob.glob(f"{rt}/wayland-*") if not p.endswith(".lock"))
        if wls:
            os.environ["WAYLAND_DISPLAY"] = os.path.basename(wls[0])
    if not os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
        hypr_root = Path(rt) / "hypr"
        if hypr_root.is_dir():
            sigs = sorted(
                (p for p in hypr_root.iterdir() if p.is_dir() and (p / ".socket.sock").exists()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            if sigs:
                os.environ["HYPRLAND_INSTANCE_SIGNATURE"] = sigs[0].name


def _run_json(cmd: list[str], env: dict[str, str] | None = None, timeout: float = 10.0) -> Any:
    res = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=timeout)
    if res.returncode != 0:
        raise RuntimeError(f"Command failed ({res.returncode}): {cmd[0]}: {res.stderr.strip() or res.stdout.strip()}")
    return json.loads(res.stdout)


def _hypr_socket_for_env(env: dict[str, str] | None) -> str | None:
    e = env if env is not None else os.environ
    rt = e.get("XDG_RUNTIME_DIR")
    sig = e.get("HYPRLAND_INSTANCE_SIGNATURE")
    if not rt or not sig:
        return None
    return hypr_ipc.socket_path(rt, sig)


def hypr_json(args: list[str], env: dict[str, str] | None = None) -> Any:
    """Query Hyprland as JSON over its IPC socket; falls back to spawning hyprctl."""
    if len(args) == 1:
        path = _hypr_socket_for_env(env)
        if path:
            try:
                return hypr_ipc.request_json(path, args[0])
            except hypr_ipc.HyprIPCError:
                pass
    return _run_json(["hyprctl", "-j", *args], env=env)


def hypr_dispatch(lua_dispatcher: str, env: dict[str, str] | None = None) -> None:
    """Run a Lua dispatcher on the compositor selected by `env` (IPC first, hyprctl fallback)."""
    path = _hypr_socket_for_env(env)
    if path:
        try:
            hypr_ipc.dispatch(path, lua_dispatcher, timeout=8.0)
            return
        except hypr_ipc.HyprIPCError as exc:
            if exc.sent:
                # The command reached the compositor and may have run (e.g. a slow reply to an exec): replaying
                # it through hyprctl would start the app twice. Surface the error instead.
                raise
    subprocess.check_call(["hyprctl", "dispatch", lua_dispatcher], env=env, stdout=subprocess.DEVNULL)


# The bridge installs its persistent cua-driver connection here so internal calls
# (window lookup, session reaping) do not spawn a `cua-driver call` process each.
_DRIVER_CALL: Callable[[str, dict[str, Any]], Any] | None = None
_TLS = threading.local()  # `no_driver` marks background threads that must not share the bridge's connection


def set_driver_call(fn: Callable[[str, dict[str, Any]], Any] | None) -> None:
    global _DRIVER_CALL
    _DRIVER_CALL = fn


def cua_call(tool: str, payload: dict[str, Any] | None = None, *, socket_path: Path | None = None, env: dict[str, str] | None = None) -> Any:
    sock = socket_path or MAIN_SOCKET
    if _DRIVER_CALL is not None and sock == MAIN_SOCKET and env is None and not getattr(_TLS, "no_driver", False):
        return _DRIVER_CALL(tool, payload or {})
    cmd = [CUA_BIN, "call", "--socket", str(sock), tool]
    if payload is not None:
        cmd.append(json.dumps(payload))
    return _run_json(cmd, env=env, timeout=12.0)


def _unix_socket_accepts(path: Path) -> bool:
    import socket as _socket

    s = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
    try:
        s.settimeout(0.5)
        s.connect(str(path))
        return True
    except OSError:
        return False
    finally:
        s.close()


def ensure_main_daemon() -> bool:
    """Verify the user cua-driver socket is online, starting the systemd unit if installed."""
    # Fast path: a socket that accepts a connection is a live daemon. No health_report
    # subprocess (about 20 ms); real failures surface on the first actual tool call.
    if MAIN_SOCKET.exists() and _unix_socket_accepts(MAIN_SOCKET):
        return True
    subprocess.run(["systemctl", "--user", "start", "cua-driver.service"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(100):
        if MAIN_SOCKET.exists() and _unix_socket_accepts(MAIN_SOCKET):
            return True
        time.sleep(0.03)
    return False


def restart_main_daemon() -> bool:
    subprocess.run(["systemctl", "--user", "restart", "cua-driver.service"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(40):
        if MAIN_SOCKET.exists():
            try:
                cua_call("health_report", {})
                return True
            except Exception:
                pass
        time.sleep(0.1)
    return False


def _ensure_private_rt_root() -> None:
    if SB_RT_ROOT.is_symlink():
        raise ConfigSecurityError(f"Refusing symlink sandbox runtime root: {SB_RT_ROOT}")
    if SB_RT_ROOT.exists():
        st = os.lstat(SB_RT_ROOT)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            raise ConfigSecurityError(f"Sandbox runtime root not owned by current user: {SB_RT_ROOT}")
        os.chmod(SB_RT_ROOT, 0o700)
    else:
        SB_RT_ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(SB_RT_ROOT, 0o700)


def sandbox_meta_path(name: str) -> Path:
    return SANDBOX_STATE_DIR / f"{sanitize_slug(name, 'sb')}.json"


def sandbox_env(meta: dict[str, Any], backend: str = "wayland") -> dict[str, str]:
    env = dict(os.environ)
    env["XDG_RUNTIME_DIR"] = str(meta["runtime_dir"])
    env["WAYLAND_DISPLAY"] = str(meta["wayland_display"])
    env["HYPRLAND_INSTANCE_SIGNATURE"] = str(meta["hypr_sig"])
    env["DBUS_SESSION_BUS_ADDRESS"] = str(meta["dbus_address"])
    env["XDG_SESSION_TYPE"] = "wayland"
    env["XDG_CURRENT_DESKTOP"] = "Hyprland"
    env["CUA_DRIVER_FAST_PATH"] = "on"
    env["QT_ACCESSIBILITY"] = "1"
    env["QT_LINUX_ACCESSIBILITY_ALWAYS_ON"] = "1"
    env["ACCESSIBILITY_ENABLED"] = "1"
    env["GTK_A11Y"] = "atspi"
    if meta.get("display"):
        env["DISPLAY"] = str(meta["display"])
    if meta.get("xauthority"):
        env["XAUTHORITY"] = str(meta["xauthority"])
    if backend == "x11":
        env["CUA_DRIVER_RS_ENABLE_WAYLAND"] = "0"
        env.pop("WAYLAND_DISPLAY", None)
    else:
        env["CUA_DRIVER_RS_ENABLE_WAYLAND"] = "1"
    return env


def _target_gone(kind: str, num: int) -> bool:
    if kind == "pgid":
        try:
            os.killpg(num, 0)
            return False
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
    try:
        os.waitpid(num, os.WNOHANG)  # reap it if it is our own child (a zombie still answers kill 0)
    except ChildProcessError:
        pass
    except OSError:
        pass
    return not pid_alive(num)


def _kill_targets(targets: list[tuple[str, int]]) -> None:
    """SIGTERM every target at once, wait for them to exit, then SIGKILL stragglers."""
    pending = list(targets)
    for sig, grace in ((signal.SIGTERM, 0.8), (signal.SIGKILL, 0.3)):
        sent: list[tuple[str, int]] = []
        for kind, num in pending:
            try:
                if kind == "pgid":
                    os.killpg(num, sig)
                else:
                    os.kill(num, sig)
                sent.append((kind, num))
            except (ProcessLookupError, PermissionError):
                pass
        if not sent:
            return
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            pending = [t for t in sent if not _target_gone(*t)]
            if not pending:
                return
            time.sleep(0.01)
        pending = [t for t in sent if not _target_gone(*t)]
        if not pending:
            return


def _kill_pid_tree(pid: int | None, pgid: int | None = None) -> None:
    targets: list[tuple[str, int]] = []
    if pgid and int(pgid) > 1 and int(pgid) != os.getpgrp():
        targets.append(("pgid", int(pgid)))
    elif pid and int(pid) > 1 and int(pid) != os.getpid():
        targets.append(("pid", int(pid)))
    _kill_targets(targets)


def cleanup_sandbox_meta(meta: dict[str, Any], meta_file: Path | None = None) -> None:
    targets: list[tuple[str, int]] = []
    for key in ("wl_daemon_pid", "x11_daemon_pid"):
        pid = meta.get(key)
        if pid and pid_alive(pid) and int(pid) > 1 and int(pid) != os.getpid():
            targets.append(("pid", int(pid)))
    pgid, hpid = meta.get("pgid"), meta.get("hypr_pid")
    rt_hint = meta.get("runtime_dir")
    if not pgid and not hpid and rt_hint and str(rt_hint).startswith(str(SB_RT_ROOT) + "/"):
        # A provisional (still booting) meta: the launcher records its process group in the runtime dir.
        try:
            pgid = int((Path(rt_hint) / "hypr.pgid").read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            pgid = None
    if pgid and int(pgid) > 1 and int(pgid) != os.getpgrp():
        targets.append(("pgid", int(pgid)))
    elif hpid and int(hpid) > 1 and int(hpid) != os.getpid():
        targets.append(("pid", int(hpid)))
    _kill_targets(targets)
    rt = meta.get("runtime_dir")
    if rt and str(rt).startswith(str(SB_RT_ROOT) + "/"):
        shutil.rmtree(rt, ignore_errors=True)
    if meta_file and meta_file.exists():
        try:
            meta_file.unlink()
        except OSError:
            pass


def load_sandbox(name: str) -> dict[str, Any] | None:
    p = sandbox_meta_path(name)
    if not p.is_file() or p.is_symlink():
        return None
    try:
        meta = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None
    if meta.get("booting") and _boot_in_flight(meta):
        return None  # another process is still booting it: not usable yet, and not ours to clean up
    if _sandbox_alive(meta):
        return meta
    cleanup_sandbox_meta(meta, p)
    return None


def _owner_alive(meta: dict[str, Any]) -> bool:
    """Pooled sandboxes belong to the bridge that booted them; no owner, no pool entry."""
    owner = meta.get("owner_pid")
    return bool(owner) and pid_alive(int(owner))


BOOT_INFLIGHT_MAX_SEC = 90.0


def _boot_in_flight(meta: dict[str, Any]) -> bool:
    """A provisional meta whose booting process is alive and not overdue."""
    if not meta.get("booting") or not _owner_alive(meta):
        return False
    return (time.time() - float(meta.get("created_at") or 0.0)) < BOOT_INFLIGHT_MAX_SEC


def _sandbox_alive(meta: dict[str, Any]) -> bool:
    if meta.get("driverless"):
        # A desk belongs to the MCP server that opened it: once that is gone, so is the desk.
        sock = Path(str(meta.get("runtime_dir") or "/nonexistent")) / str(meta.get("wayland_display") or "none")
        return pid_alive(meta.get("hypr_pid")) and _owner_alive(meta) and sock.exists()
    return pid_alive(meta.get("hypr_pid")) and Path(meta.get("wl_socket", "")).exists()


def list_sandboxes(*, prune_dead: bool = True, include_pooled: bool = True, include_booting: bool = False) -> list[dict[str, Any]]:
    if not SANDBOX_STATE_DIR.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for p in sorted(SANDBOX_STATE_DIR.glob("*.json")):
        if p.is_symlink():
            continue
        try:
            meta = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if meta.get("booting") and _boot_in_flight(meta):
            # Provisional meta of a boot in progress (possibly in another process): never pruned from under
            # it; only stop-all asks to see it so that it can be torn down.
            if include_booting:
                out.append(meta)
            continue
        alive = _sandbox_alive(meta) and not meta.get("booting")
        orphan = bool(meta.get("pooled")) and not _owner_alive(meta)
        if alive and not orphan:
            if include_pooled or not meta.get("pooled"):
                out.append(meta)
        elif prune_dead:
            cleanup_sandbox_meta(meta, p)
    return out


def count_pooled() -> int:
    return sum(1 for m in list_sandboxes(prune_dead=False, include_booting=True) if m.get("pooled"))


def _write_meta(meta: dict[str, Any]) -> None:
    clean = {k: v for k, v in meta.items() if k not in ("reused", "timings_ms", "from_pool")}
    meta_p = sandbox_meta_path(str(meta["name"]))
    tmp = meta_p.with_suffix(".tmp")
    tmp.write_text(json.dumps(clean, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, meta_p)


# ---- warm pool wiring ---------------------------------------------------------

_POOL: WarmPool | None = None


def _boot_gate_slots() -> int:
    try:
        return max(1, int((load_config().get("concurrency") or {}).get("max_boots", 3)))
    except Exception:
        return 3


def get_pool() -> WarmPool | None:
    return _POOL


def pool_settings() -> dict[str, Any]:
    cfg = load_config().get("pool") or {}
    env_size = os.environ.get("OMARCHY_CUA_POOL_SIZE", "").strip()
    size = int(env_size) if env_size.isdigit() else int(cfg.get("size", 1))
    return {
        "size": max(0, min(4, size)),
        "idle_timeout_sec": float(cfg.get("idle_timeout_sec", 300.0)),
        "refill_idle_sec": float(cfg.get("refill_idle_sec", 1.0)),
        "max_total": int(cfg.get("max_total", 2)),
        "max_cpu_busy": float(cfg.get("max_cpu_busy", 0.85)),
    }


def start_pool() -> WarmPool | None:
    """Create and start this process's warm pool (size 0 disables it). Idempotent."""
    global _POOL
    if _POOL is not None:
        return _POOL
    st = pool_settings()
    if st["size"] <= 0:
        return None
    sampler = CpuSampler()

    def load_ok() -> bool:
        # Instantaneous busy fraction, not the 1-minute load average: that stays high for minutes
        # after a burst and would starve the refill long after the machine calmed down.
        return sampler.busy() <= st["max_cpu_busy"]

    def boot() -> dict[str, Any]:
        name = "pool-" + hashlib.sha256(f"{time.time_ns()}-{os.getpid()}".encode()).hexdigest()[:6]
        # Never queue behind real agents for a boot slot: skip this round instead.
        return _boot_sandbox(name, width=1280, height=800, show_cursor=False, pooled=True, gate_wait=False)

    _POOL = WarmPool(
        size=st["size"],
        boot_fn=boot,
        destroy_fn=lambda m: destroy_sandbox(str(m["name"])),
        alive_fn=_sandbox_alive,
        idle_timeout_sec=st["idle_timeout_sec"],
        refill_idle_sec=st["refill_idle_sec"],
        load_ok_fn=load_ok,
        capacity_ok_fn=lambda: count_pooled() < st["max_total"],
        revoked_fn=lambda armed_wall: _stop_all_epoch() > armed_wall,
    )
    _POOL.start()
    return _POOL


STOP_ALL_MARK = STATE_DIR / "stop-all.mark"


def _stop_all_epoch() -> float:
    try:
        return STOP_ALL_MARK.stat().st_mtime
    except OSError:
        return 0.0


def _mark_stop_all() -> None:
    try:
        STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        STOP_ALL_MARK.write_text(str(time.time()), encoding="utf-8")
    except OSError:
        pass


def stop_pool() -> int:
    """Destroy this process's pooled sandboxes (bridge exit)."""
    global _POOL
    pool, _POOL = _POOL, None
    return pool.close() if pool else 0


def _client_count(meta: dict[str, Any]) -> int:
    return len(hypr_json(["clients"], env=sandbox_env(meta, "wayland")))


def _adopt_pooled(meta: dict[str, Any], slug: str, width: int, height: int) -> dict[str, Any] | None:
    """Turn a pooled sandbox into a regular one called `slug`; None if it is not clean/usable."""
    try:
        if _client_count(meta) != 0:
            return None  # an app ran in it: never hand out dirty state
        if (meta.get("width"), meta.get("height")) != (width, height):
            sock = hypr_ipc.sandbox_socket_path(meta)
            hypr_ipc.eval_lua(
                sock,
                f'hl.monitor({{ output = "HEADLESS-1", mode = "{width}x{height}@60", position = "0x0", scale = 1 }})',
            )
    except Exception:
        return None
    old_file = sandbox_meta_path(str(meta["name"]))
    adopted = dict(meta)
    adopted.update({"name": slug, "pooled": False, "width": width, "height": height, "adopted_at": round(time.time(), 2)})
    adopted.pop("owner_pid", None)
    _write_meta(adopted)
    try:
        old_file.unlink()
    except OSError:
        pass
    if not _sandbox_alive(adopted):
        # A stop-all / destroy from another process landed during adoption: never hand out a dead sandbox.
        cleanup_sandbox_meta(adopted, sandbox_meta_path(slug))
        return None
    return adopted


def create_sandbox(name: str, *, width: int = 1280, height: int = 800, show_cursor: bool = False) -> dict[str, Any]:
    t0 = time.perf_counter()
    hydrate_desktop_env()
    slug = sanitize_slug(name, "sb")
    existing = load_sandbox(slug)
    if existing:
        existing["reused"] = True
        request_telemetry_publish()
        return existing

    width = max(320, min(3840, int(width)))
    height = max(240, min(2160, int(height)))

    pool = _POOL
    if pool is not None and not show_cursor:
        # Wait briefly for a boot that is already in flight: it finishes before a fresh one could.
        meta = pool.acquire(wait_sec=4.0)
        if meta is not None:
            adopted = _adopt_pooled(meta, slug, width, height)
            if adopted is not None:
                adopted["reused"] = False
                adopted["from_pool"] = True
                adopted["timings_ms"] = {"pool_handout": round((time.perf_counter() - t0) * 1000, 1)}
                request_telemetry_publish()
                return adopted
            try:
                destroy_sandbox(str(meta["name"]))
            except Exception:
                pass
    elif pool is not None:
        pool.arm()

    meta = _boot_sandbox(slug, width=width, height=height, show_cursor=show_cursor, pooled=False)
    meta["reused"] = False
    meta["from_pool"] = False
    request_telemetry_publish()
    return meta


def _boot_sandbox(
    slug: str,
    *,
    width: int,
    height: int,
    show_cursor: bool,
    pooled: bool,
    gate_wait: bool = True,
    driver: bool = True,
) -> dict[str, Any]:
    """Boot a nested Hyprland sandbox with its private Wayland cua-driver daemon."""
    gate = FileGate("boot", _boot_gate_slots())
    try:
        with gate.slot(timeout=90.0 if gate_wait else 0.0, wait=gate_wait) as queued_ms:
            meta = _boot_sandbox_unlocked(slug, width=width, height=height, show_cursor=show_cursor, pooled=pooled, driver=driver)
            meta["timings_ms"]["boot_queue"] = queued_ms
            return meta
    except GateTimeout as exc:
        raise RuntimeError(f"Sandbox '{slug}' not started: {exc}") from exc


def _boot_sandbox_unlocked(slug: str, *, width: int, height: int, show_cursor: bool, pooled: bool, driver: bool = True) -> dict[str, Any]:
    tm: dict[str, float] = {}
    t_start = t_lap = time.perf_counter()

    def lap(key: str) -> None:
        nonlocal t_lap
        now = time.perf_counter()
        tm[key] = round((now - t_lap) * 1000, 1)
        t_lap = now

    SANDBOX_STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    _ensure_private_rt_root()

    short_id = hashlib.sha256(f"{slug}-{time.time_ns()}-{os.getpid()}".encode()).hexdigest()[:4]
    rt_dir = SB_RT_ROOT / short_id
    shutil.rmtree(rt_dir, ignore_errors=True)
    rt_dir.mkdir(mode=0o700, parents=True)

    main_rt = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    main_wl = os.environ.get("WAYLAND_DISPLAY", "wayland-1")
    parent_wl_path = Path(main_rt) / main_wl
    if not parent_wl_path.exists():
        shutil.rmtree(rt_dir, ignore_errors=True)
        raise RuntimeError(f"Parent Wayland socket not found at {parent_wl_path}")
    os.symlink(parent_wl_path, rt_dir / "parent-wl")

    cfg_path = rt_dir / "hypr.lua"
    plugin_block = ""
    if driver and Path(PLUGIN_SO).exists():
        plugin_block = (
            f'hl.plugin.load("{PLUGIN_SO}")\n'
            'hl.config({ plugin = { cua = { enabled = true } } })\n'
        )
    cfg_path.write_text(
        f"""hl.config({{
  general = {{ gaps_in = 0, gaps_out = 0, border_size = 1, layout = "dwindle" }},
  animations = {{ enabled = false }},
  decoration = {{ blur = {{ enabled = false }}, shadow = {{ enabled = false }} }},
  misc = {{ disable_hyprland_logo = true, disable_splash_rendering = true, force_default_wallpaper = 0, enable_anr_dialog = false }},
  cursor = {{ inactive_timeout = 0.25 }},
  ecosystem = {{ no_update_news = true, no_donation_nag = true }},
  xwayland = {{ enabled = true }},
}})
hl.monitor({{ output = "HEADLESS-1", mode = "{width}x{height}@60", position = "0x0", scale = 1 }})
hl.monitor({{ output = "WAYLAND-1", disabled = true }})
{plugin_block}""",
        encoding="utf-8",
    )

    bus_arg = "" if driver else f"--config-file={private_bus_config(rt_dir)} "
    # A desk must not outlive the session that opened it, even if that session is SIGKILLed.
    watchdog = "" if driver else (
        f"""  G="${{STAT[4]}}" setsid bash -c "while kill -0 {os.getpid()} 2>/dev/null; do sleep 2; done; [ -d {rt_dir} ] || exit 0; """
        f"""kill -TERM -- -\\$G 2>/dev/null; sleep 2; kill -KILL -- -\\$G 2>/dev/null; rm -rf {rt_dir}; rm -f {sandbox_meta_path(slug)}" >/dev/null 2>&1 &\n"""
    )

    # The pgid is read from /proc with bash builtins only (no `ps | tr` forks on the boot path).
    launcher = rt_dir / "launch.sh"
    launcher.write_text(
        f"""#!/usr/bin/env bash
set -euo pipefail
exec setsid dbus-run-session {bus_arg}-- bash -c '
  export XDG_RUNTIME_DIR="{rt_dir}"
  export WAYLAND_DISPLAY="parent-wl"
  unset DISPLAY HYPRLAND_INSTANCE_SIGNATURE SWAYSOCK I3SOCK XAUTHORITY
  export HYPRLAND_NO_SD_VARS=1
  export HYPRLAND_NO_SD_NOTIFY=1
  export HYPRLAND_NO_SD_TARGET=1
  export HYPRLAND_NO_CRASHREPORTER=1
  export XDG_SESSION_TYPE=wayland
  export XDG_CURRENT_DESKTOP=Hyprland
  export QT_ACCESSIBILITY=1
  export QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1
  export ACCESSIBILITY_ENABLED=1
  export GTK_A11Y=atspi
  echo "$DBUS_SESSION_BUS_ADDRESS" > "{rt_dir}/dbus.addr"
  ATSPI_PID=
  {'/usr/lib/at-spi-bus-launcher --launch-immediately >/dev/null 2>&1 & ATSPI_PID=$!' if driver else 'export NO_AT_BRIDGE=1 GTK_A11Y=none QT_ACCESSIBILITY=0; unset QT_LINUX_ACCESSIBILITY_ALWAYS_ON ACCESSIBILITY_ENABLED'}
  echo "$$" > "{rt_dir}/hypr.pid"
  read -r -a STAT < /proc/$$/stat
  echo "${{STAT[4]}}" > "{rt_dir}/hypr.pgid"
{watchdog}  trap "[ -z \"$ATSPI_PID\" ] || kill $ATSPI_PID 2>/dev/null || true" EXIT
  exec Hyprland --config "{cfg_path}" > "{rt_dir}/hypr.log" 2>&1
'
""",
        encoding="utf-8",
    )
    os.chmod(launcher, 0o700)

    # DISPLAY / XAUTHORITY of the sandbox's XWayland, captured through a dispatched exec.
    probe = rt_dir / "probe.sh"
    probe.write_text(
        f"""#!/bin/sh
printf '%s|%s' "$DISPLAY" "$XAUTHORITY" > "{rt_dir}/probe.tmp" && mv "{rt_dir}/probe.tmp" "{rt_dir}/probe.out"
""",
        encoding="utf-8",
    )
    os.chmod(probe, 0o700)
    lap("prepare")

    ws_name = f"name:cua-sb-{slug}"
    # Provisional meta BEFORE anything is launched: from here on stop-all and orphan pruning can find (and tear
    # down) this boot even if the bridge dies mid-boot. The launcher records its process group in rt_dir.
    provisional: dict[str, Any] = {
        "name": slug,
        "host_workspace": ws_name,
        "runtime_dir": str(rt_dir),
        "booting": True,
        "owner_pid": os.getpid(),
        "created_at": round(time.time(), 2),
    }
    if pooled:
        provisional["pooled"] = True
    _write_meta(provisional)
    hypr_dispatch(f'hl.dsp.exec_cmd({lua_quote("exec " + str(launcher))}, {{ workspace = {lua_quote(ws_name + " silent")} }})')
    lap("dispatch_launcher")

    sig = wl_sock_name = dbus_addr = None
    hypr_pid = pgid = 0
    deadline = time.monotonic() + 12.0
    while time.monotonic() < deadline:
        wls = [os.path.basename(p) for p in glob.glob(f"{rt_dir}/wayland-*") if not p.endswith(".lock")]
        sigs = [os.path.basename(p) for p in glob.glob(f"{rt_dir}/hypr/*") if os.path.isdir(p)]
        if (
            wls
            and sigs
            and (rt_dir / "dbus.addr").exists()
            and (rt_dir / "hypr.pid").exists()
            and (rt_dir / "hypr.pgid").exists()
            and os.path.exists(hypr_ipc.socket_path(rt_dir, sorted(sigs)[0]))
        ):
            wl_sock_name = sorted(wls)[0]
            sig = sorted(sigs)[0]
            dbus_addr = (rt_dir / "dbus.addr").read_text(encoding="utf-8").strip()
            hypr_pid = int((rt_dir / "hypr.pid").read_text(encoding="utf-8").strip())
            pgid = int((rt_dir / "hypr.pgid").read_text(encoding="utf-8").strip())
            if dbus_addr:
                break
        time.sleep(0.004)
    lap("wait_compositor")

    if not (sig and wl_sock_name and dbus_addr and hypr_pid):
        log_tail = (rt_dir / "hypr.log").read_text(encoding="utf-8", errors="ignore")[-1200:] if (rt_dir / "hypr.log").exists() else ""
        cleanup_sandbox_meta(provisional, sandbox_meta_path(slug))
        shutil.rmtree(rt_dir, ignore_errors=True)
        raise RuntimeError(f"Sandbox '{slug}' failed to start.\n{log_tail}")

    base_meta: dict[str, Any] = {
        "name": slug,
        "host_workspace": ws_name,
        "runtime_dir": str(rt_dir),
        "wayland_display": wl_sock_name,
        "hypr_sig": sig,
        "dbus_address": dbus_addr,
        "hypr_pid": hypr_pid,
        "pgid": pgid,
        "width": width,
        "height": height,
        "show_cursor": bool(show_cursor),
        "created_at": round(time.time(), 2),
        "booting": True,
        "owner_pid": os.getpid(),
    }
    if pooled:
        base_meta["pooled"] = True
    _write_meta(base_meta)  # now with the compositor pid / pgid: still provisional until fully up
    senv = sandbox_env(base_meta, "wayland")
    sb_sock = hypr_ipc.sandbox_socket_path(base_meta)

    def abort(msg: str) -> None:
        cleanup_sandbox_meta(base_meta, sandbox_meta_path(slug))
        raise RuntimeError(msg)

    if not hypr_ipc.wait_ready(sb_sock, 8.0):
        abort(f"Sandbox '{slug}' compositor IPC never became ready.")
    lap("ipc_ready")

    # Probe XWayland's DISPLAY first so the daemon env is complete, then create the output
    # and start the cua-driver daemon in parallel (the output takes ~300 ms; the daemon ~60 ms).
    try:
        hypr_ipc.dispatch(sb_sock, f'hl.dsp.exec_cmd({lua_quote("exec " + str(probe))})')
    except hypr_ipc.HyprIPCError:
        pass
    probe_out = rt_dir / "probe.out"
    for _ in range(250):
        if probe_out.exists():
            break
        time.sleep(0.002)
    if probe_out.exists():
        disp, _, xauth = probe_out.read_text(encoding="utf-8", errors="ignore").partition("|")
        if disp:
            base_meta["display"] = disp
        if xauth:
            base_meta["xauthority"] = xauth
    lap("probe_display")
    base_meta["portal_env_primed"] = driver and prime_activation_environment(base_meta)
    lap("prime_activation_env")

    out_err: list[str] = []

    def make_output() -> None:
        end = time.monotonic() + 8.0
        while time.monotonic() < end:
            try:
                if hypr_ipc.request(sb_sock, "output create headless HEADLESS-1", timeout=5.0).strip() == "ok":
                    break
            except hypr_ipc.HyprIPCError:
                pass
            time.sleep(0.01)
        else:
            out_err.append("headless output could not be created")
            return
        end = time.monotonic() + 2.0
        while time.monotonic() < end:
            try:
                if any(m.get("name") == "HEADLESS-1" for m in hypr_ipc.request_json(sb_sock, "monitors")):
                    return
            except hypr_ipc.HyprIPCError:
                pass
            time.sleep(0.005)
        out_err.append("headless output did not appear")

    out_thread = threading.Thread(target=make_output, daemon=True)
    out_thread.start()

    wl_sock = rt_dir / "cua-wl.sock"
    if driver:
        cursor_flags = (
            ["--cursor-reduced-motion", "off", "--glide-ms", "120", "--dwell-ms", "20"]
            if show_cursor
            else ["--no-overlay", "--glide-ms", "0", "--dwell-ms", "0", "--cursor-reduced-motion", "on"]
        )
        wl_pidf = rt_dir / "cua-wl.pid"
        with open(rt_dir / "cua-wl.log", "w", encoding="utf-8") as wl_log:
            wl_proc = subprocess.Popen(
                [CUA_BIN, "serve", *cursor_flags, "--socket", str(wl_sock), "--pid-file", str(wl_pidf)],
                env=sandbox_env(base_meta, "wayland"),
                stdout=wl_log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        base_meta["wl_daemon_pid"] = wl_proc.pid
        _write_meta(base_meta)  # so a teardown from another process also finds the daemon
        for _ in range(1500):
            if wl_sock.exists():
                break
            time.sleep(0.004)
        lap("wl_daemon")
    out_thread.join(timeout=10.0)
    lap("output_join")
    if out_err:
        abort(f"Sandbox '{slug}': {out_err[0]}")
    if driver:
        if not wl_sock.exists():
            abort(f"Sandbox '{slug}' Wayland cua-driver daemon failed to start.")
        base_meta["wl_socket"] = str(wl_sock)
    else:
        base_meta["driverless"] = True

    tm["total"] = round((time.perf_counter() - t_start) * 1000, 1)
    base_meta.pop("booting", None)
    if not pooled and driver:
        base_meta.pop("owner_pid", None)
    _write_meta(base_meta)
    if not _sandbox_alive(base_meta):
        # Torn down underneath us (stop-all from another process): do not hand out a dead compositor.
        abort(f"Sandbox '{slug}' was stopped while it was booting.")
    # Notifications are cosmetic and unused in a headless output; clear them off the hot path.
    threading.Thread(target=lambda: _quiet(lambda: hypr_ipc.request(sb_sock, "dismissnotify -1", timeout=1.0)), daemon=True).start()
    out = dict(base_meta)
    out["timings_ms"] = tm
    return out


def private_bus_config(rt_dir: Path) -> Path:
    """
    A session bus that can start nothing. The stock one would launch portals, keyrings and file choosers on demand
    with the user's real home folder, so an app on a desk could show the user's files to an agent.
    """
    p = rt_dir / "bus.conf"
    p.write_text(
        '<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN" "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">\n'
        f"<busconfig><type>session</type><listen>unix:path={rt_dir}/bus.sock</listen><auth>EXTERNAL</auth>"
        '<policy context="default"><allow send_destination="*" eavesdrop="true"/><allow eavesdrop="true"/><allow own="*"/></policy></busconfig>\n'
    )
    return p


def boot_desk(name: str, *, width: int, height: int) -> dict[str, Any]:
    """Boot a sandbox without cua-driver, for `engine.desk` (direct Wayland input and capture)."""
    hydrate_desktop_env()
    slug = sanitize_slug(name, "desk")
    if load_sandbox(slug):
        raise RuntimeError(f"'{slug}' is already in use by another session. Pick another desk name.")
    return _boot_sandbox(slug, width=width, height=height, show_cursor=False, pooled=False, driver=False)


def _quiet(fn: Callable[[], Any]) -> None:
    try:
        fn()
    except Exception:
        pass


def ensure_x11_daemon(name: str) -> dict[str, Any]:
    """Start the sandbox's X11 cua-driver daemon on first use (most sandboxes never need it)."""
    import fcntl

    slug = sanitize_slug(name, "sb")
    meta = load_sandbox(slug)
    if not meta:
        raise RuntimeError(f"Sandbox '{name}' is not running; call cua_sandbox_create first.")
    if meta.get("x11_socket") and Path(meta["x11_socket"]).exists() and pid_alive(meta.get("x11_daemon_pid")):
        return meta
    if not meta.get("display"):
        raise RuntimeError(f"Sandbox '{name}' has no XWayland display; the x11 backend is unavailable.")
    rt_dir = Path(meta["runtime_dir"])
    with open(rt_dir / "x11.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        meta = load_sandbox(slug) or meta  # another process may have started it while we waited
        if meta.get("x11_socket") and Path(meta["x11_socket"]).exists() and pid_alive(meta.get("x11_daemon_pid")):
            return meta
        x11_sock = rt_dir / "cua-x11.sock"
        x11_pidf = rt_dir / "cua-x11.pid"
        with open(rt_dir / "cua-x11.log", "w", encoding="utf-8") as x11_log:
            proc = subprocess.Popen(
                [CUA_BIN, "serve", "--no-overlay", "--glide-ms", "0", "--dwell-ms", "0", "--cursor-reduced-motion", "on", "--socket", str(x11_sock), "--pid-file", str(x11_pidf)],
                env=sandbox_env(meta, "x11"),
                stdout=x11_log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        for _ in range(1500):
            if x11_sock.exists():
                break
            time.sleep(0.004)
        if not x11_sock.exists():
            _kill_pid_tree(proc.pid)
            raise RuntimeError(f"Sandbox '{name}' X11 cua-driver daemon failed to start.")
        meta["x11_socket"] = str(x11_sock)
        meta["x11_daemon_pid"] = proc.pid
        _write_meta(meta)
        return meta


def destroy_sandbox(name: str) -> dict[str, Any]:
    slug = sanitize_slug(name, "sb")
    p = sandbox_meta_path(slug)
    if not p.exists():
        request_telemetry_publish()
        return {"ok": True, "name": slug, "status": "not_found"}
    try:
        meta = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        meta = {}
    cleanup_sandbox_meta(meta, p)
    request_telemetry_publish()
    return {"ok": True, "name": slug, "status": "destroyed"}


def focus_sandbox_workspace(name: str, workspace: str | int = "1") -> dict[str, Any]:
    meta = load_sandbox(name)
    if not meta:
        raise RuntimeError(f"Sandbox '{name}' is not running.")
    ws_str = str(workspace).strip()
    if not re.match(r"^(?:[1-9][0-9]?|name:[a-z0-9._-]{1,32})$", ws_str):
        raise ConfigSecurityError(f"Invalid sandbox workspace target: {ws_str!r}")
    senv = sandbox_env(meta, "wayland")
    hypr_dispatch(f"hl.dsp.focus({{ workspace = {lua_quote(ws_str)} }})", env=senv)
    return {"ok": True, "sandbox": meta["name"], "workspace": ws_str}


def resolve_desktop_command(app_name: str) -> str:
    """Resolve an executable name or .desktop identifier safely."""
    app_name = app_name.strip()
    if not app_name:
        raise ValueError("app command is required")
    first = shlex.split(app_name)[0]
    if shutil.which(first) or Path(first).exists():
        return app_name
    search_dirs = [
        Path.home() / ".local/share/applications",
        Path("/usr/local/share/applications"),
        Path("/usr/share/applications"),
    ]
    needle = app_name.lower()
    for d in search_dirs:
        if not d.is_dir():
            continue
        for df in d.glob("*.desktop"):
            stem = df.stem.lower()
            try:
                text = df.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            name_m = re.search(r"^Name=(.+)$", text, re.MULTILINE)
            dname = name_m.group(1).strip().lower() if name_m else ""
            if needle in (stem, dname) or stem.endswith(f".{needle}"):
                exec_m = re.search(r"^Exec=(.+)$", text, re.MULTILINE)
                if exec_m:
                    cleaned = re.sub(r"%[fFuUdDnNickvm]", "", exec_m.group(1)).strip()
                    if cleaned:
                        return cleaned
    return app_name


_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")


def env_prefix(env: dict[str, Any] | None) -> str:
    """`env K=V ...` command prefix for a per-launch environment (clean HOME, GDK_BACKEND, TMPDIR, ...)."""
    if not env:
        return ""
    if not isinstance(env, dict):
        raise ValueError("`env` must be an object of NAME: value strings.")
    parts: list[str] = []
    for k, v in env.items():
        if not _ENV_NAME_RE.match(str(k)):
            raise ValueError(f"Invalid environment variable name: {k!r}")
        val = str(v)
        if "\n" in val or "\x00" in val:
            raise ValueError(f"Environment value for {k} contains a control character.")
        parts.append(f"{k}={shlex.quote(val)}")
    return "env " + " ".join(parts) + " "


_ACTIVATION_VARS = (
    "XDG_RUNTIME_DIR",
    "WAYLAND_DISPLAY",
    "DISPLAY",
    "XAUTHORITY",
    "HYPRLAND_INSTANCE_SIGNATURE",
    "DBUS_SESSION_BUS_ADDRESS",
    "XDG_SESSION_TYPE",
    "XDG_CURRENT_DESKTOP",
)


def prime_activation_environment(meta: dict[str, Any], run: Callable[..., Any] | None = None) -> bool:
    """
    Make D-Bus-activated services (xdg-desktop-portal and its file chooser, notification daemons, ...) start inside
    the sandbox. `dbus-run-session` hands every activated service the environment of the process that started it,
    which is the bridge's, so a portal file chooser would otherwise open on the USER'S real desktop and take its
    focus. The sandbox bus's activation environment is overwritten with the sandbox's own values; HOME and the user's
    other variables are deliberately left alone.
    """
    runner = run or subprocess.run
    env = sandbox_env(meta, "wayland")
    pairs = [f"{k}={env[k]}" for k in _ACTIVATION_VARS if env.get(k)]
    if not pairs:
        return False
    try:
        res = runner(
            ["dbus-update-activation-environment", *pairs],
            env={**os.environ, "DBUS_SESSION_BUS_ADDRESS": str(meta["dbus_address"])},
            capture_output=True,
            timeout=4,
        )
        return getattr(res, "returncode", 1) == 0
    except (OSError, subprocess.SubprocessError, KeyError):
        return False


WindowLookup = Callable[[int, str | None, str], "str | int | None"]


def _lookup_window_id(
    lookup: WindowLookup | None,
    pid: int,
    sandbox: str | None,
    backend: str,
    *,
    budget_sec: float,
) -> Any:
    """Poll the driver for the window id of `pid`, so callers get it straight from the launch."""
    if lookup is None or not pid:
        return None
    end = time.monotonic() + budget_sec
    while True:
        try:
            wid = lookup(int(pid), sandbox, backend)
        except Exception:
            wid = None
        if wid is not None:
            return wid
        if time.monotonic() >= end:
            return None
        time.sleep(0.01)


def _wait_new_client(env: dict[str, str] | None, before: set[Any], pred: Callable[[dict[str, Any]], bool], wait_sec: float) -> dict[str, Any] | None:
    deadline = time.monotonic() + max(1.0, float(wait_sec))
    while time.monotonic() < deadline:
        for c in hypr_json(["clients"], env=env):
            if c.get("address") not in before and pred(c):
                return c
        time.sleep(0.004)
    return None


def _wait_client_focused(env: dict[str, str], address: str | None, budget_sec: float) -> bool:
    """Sandbox readiness: the new window is mapped and the compositor has given it keyboard focus.

    Keystrokes sent before that point are dropped, which is what made typed text vanish under load.
    The budget scales with machine load because focus lands later when the compositor is starved.
    """
    if not address:
        return False
    path = _hypr_socket_for_env(env)
    if not path:
        return False
    end = time.monotonic() + budget_sec
    while True:
        try:
            if (hypr_ipc.request_json(path, "activewindow") or {}).get("address") == address:
                return True
        except hypr_ipc.HyprIPCError:
            return False
        if time.monotonic() >= end:
            return False
        time.sleep(0.004)


def launch_isolated_app(
    app: str,
    *,
    slot: str = "agent",
    sandbox: str | None = None,
    workspace: str | None = None,
    wait_sec: float = 8.0,
    window_lookup: WindowLookup | None = None,
    env: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Launch an app silently on a Tier-1 named workspace or inside a Tier-2 sandbox.

    `env` is a per-launch environment (clean HOME / XDG dirs, GDK_BACKEND, TMPDIR ...) applied to this app only.

    Returns the window id directly when `window_lookup(pid, sandbox, backend)` is supplied
    (the bridge passes its persistent driver connection), so callers need not poll
    `list_windows` themselves.
    """
    t0 = time.perf_counter()
    hydrate_desktop_env()
    cmd_str = env_prefix(env) + resolve_desktop_command(app)

    if sandbox:
        meta = load_sandbox(sandbox) or create_sandbox(sandbox)
        senv = sandbox_env(meta, "wayland")
        before = {c.get("address") for c in hypr_json(["clients"], env=senv)}
        target_ws = str(workspace or "1").strip()
        if not re.match(r"^(?:[1-9][0-9]?|name:[a-z0-9._-]{1,32})$", target_ws):
            target_ws = "1"
        hypr_dispatch(f'hl.dsp.exec_cmd({lua_quote("exec " + cmd_str)}, {{ workspace = {lua_quote(target_ws)} }})', env=senv)
        new_client = _wait_new_client(senv, before, lambda _c: True, wait_sec)
        t_client = time.perf_counter()
        focused = bool(new_client) and _wait_client_focused(senv, new_client.get("address"), min(float(wait_sec), 1.0 * load_scale()))
        t_focus = time.perf_counter()
        backend = "x11" if (new_client and new_client.get("xwayland")) else "wayland"
        win_id = None
        if new_client:
            if backend == "x11":
                try:
                    ensure_x11_daemon(meta["name"])
                except Exception:
                    win_id = None
            win_id = _lookup_window_id(window_lookup, int(new_client.get("pid") or 0), meta["name"], backend, budget_sec=min(3.0, float(wait_sec)))
        request_telemetry_publish()
        return {
            "ok": new_client is not None,
            "tier": "tier2-sandbox",
            "sandbox": meta["name"],
            "workspace": target_ws,
            "pid": new_client.get("pid") if new_client else None,
            "window_id": win_id,
            "address": new_client.get("address") if new_client else None,
            "class": new_client.get("class") if new_client else None,
            "title": new_client.get("title") if new_client else None,
            "xwayland": bool(new_client.get("xwayland")) if new_client else False,
            "recommended_backend": backend,
            "focused": focused,
            "timings_ms": {
                "client_appeared": round((t_client - t0) * 1000, 1),
                "focus_ready": round((t_focus - t_client) * 1000, 1),
                "window_id": round((time.perf_counter() - t_focus) * 1000, 1),
            },
        }

    # Tier 1: Main Hyprland silent named workspace
    clean_slot = sanitize_slug(slot, "agent")
    ws_name = f"name:cua-{clean_slot}"
    before = {c.get("address") for c in hypr_json(["clients"])}
    hypr_dispatch(f'hl.dsp.exec_cmd({lua_quote("exec " + cmd_str)}, {{ workspace = {lua_quote(ws_name + " silent")} }})')
    target_ws_short = f"cua-{clean_slot}"
    new_client = _wait_new_client(None, before, lambda c: ((c.get("workspace") or {}).get("name") or "") == target_ws_short, wait_sec)
    t_client = time.perf_counter()

    win_id = None
    if new_client:
        win_id = _lookup_window_id(window_lookup, int(new_client.get("pid") or 0), None, "wayland", budget_sec=min(3.0, float(wait_sec)))
        if win_id is None and window_lookup is None and ensure_main_daemon():
            try:
                lw = cua_call("list_windows", {})
                for w in lw.get("windows") or []:
                    if int(w.get("pid") or -1) == int(new_client.get("pid") or -2):
                        win_id = w.get("window_id")
                        break
            except Exception:
                pass

    request_telemetry_publish()
    return {
        "ok": new_client is not None,
        "tier": "tier1-silent",
        "workspace": ws_name,
        "slot": clean_slot,
        "pid": new_client.get("pid") if new_client else None,
        "window_id": win_id,
        "address": new_client.get("address") if new_client else None,
        "class": new_client.get("class") if new_client else None,
        "title": new_client.get("title") if new_client else None,
        "xwayland": bool(new_client.get("xwayland")) if new_client else False,
        "timings_ms": {
            "client_appeared": round((t_client - t0) * 1000, 1),
            "window_id": round((time.perf_counter() - t_client) * 1000, 1),
        },
    }


def list_agent_workspaces() -> list[dict[str, Any]]:
    hydrate_desktop_env()
    try:
        clients = hypr_json(["clients"])
    except Exception:
        return []
    grouped: dict[str, dict[str, Any]] = {}
    for c in clients:
        ws = (c.get("workspace") or {}).get("name") or ""
        if ws.startswith("cua-") and not ws.startswith("cua-sb-"):
            entry = grouped.setdefault(
                ws,
                {"name": ws, "full_name": f"name:{ws}", "slot": ws[4:], "windows": 0, "apps": []},
            )
            entry["windows"] += 1
            cls = str(c.get("class") or "window")[:28]
            if cls not in entry["apps"] and len(entry["apps"]) < 4:
                entry["apps"].append(cls)
    return sorted(grouped.values(), key=lambda x: x["name"])


def close_agent_workspace(slot_or_name: str) -> dict[str, Any]:
    hydrate_desktop_env()
    raw = (slot_or_name or "").strip()
    if raw.startswith("name:"):
        raw = raw[5:]
    if raw.startswith("cua-"):
        raw = raw[4:]
    slug = sanitize_slug(raw, "")
    if not slug:
        raise ConfigSecurityError("Invalid workspace slot.")
    target_ws = f"cua-{slug}"
    closed = 0
    terminated_pids: set[int] = set()
    for c in hypr_json(["clients"]):
        ws = (c.get("workspace") or {}).get("name") or ""
        if ws != target_ws:
            continue
        pid = int(c.get("pid") or 0)
        if pid > 1 and pid != os.getpid() and pid not in terminated_pids and pid_alive(pid):
            try:
                os.kill(pid, signal.SIGTERM)
                terminated_pids.add(pid)
                closed += 1
                continue
            except OSError:
                pass
        addr = c.get("address") or ""
        if re.match(r"^0x[0-9a-fA-F]+$", addr):
            try:
                hypr_dispatch(f'hl.dsp.window.close({lua_quote("address:" + addr)})')
            except Exception:
                pass
            closed += 1
    request_telemetry_publish()
    return {"ok": True, "workspace": f"name:{target_ws}", "closed_windows": closed}


def peek_agent_workspace(workspace_name: str) -> dict[str, Any]:
    """
    Deliberately switch the user's focus to an agent workspace (ONLY invoked
    when the user explicitly clicks 'Peek' in the bar widget or runs CLI peek).
    Strictly restricted to cua-* / cua-sb-* named workspaces.
    """
    hydrate_desktop_env()
    raw = (workspace_name or "").strip()
    if raw.startswith("name:"):
        raw = raw[5:]
    if not re.match(r"^cua-(?:sb-)?[a-z0-9][a-z0-9._-]{0,31}$", raw):
        raise ConfigSecurityError(f"Refusing to peek non-agent workspace: {workspace_name!r}")
    ws_full = f"name:{raw}"
    subprocess.check_call(
        ["hyprctl", "dispatch", f"hl.dsp.focus({{ workspace = {lua_quote(ws_full)} }})"],
        stdout=subprocess.DEVNULL,
    )
    return {"ok": True, "workspace": ws_full}


def reap_sessions() -> dict[str, Any]:
    hydrate_desktop_env()
    if not ensure_main_daemon():
        return {"ok": False, "ended": 0, "error": "cua-driver daemon offline"}
    ended = 0
    try:
        ls = cua_call("list_sessions", {})
        for s in ls.get("sessions") or []:
            sid = s.get("session") or s.get("session_id") or s.get("id")
            if sid:
                try:
                    cua_call("end_session", {"session": sid})
                    ended += 1
                except Exception:
                    pass
    except Exception as exc:
        return {"ok": False, "ended": ended, "error": str(exc)}
    publish_telemetry_snapshot()
    return {"ok": True, "ended": ended}


def emergency_stop_all() -> dict[str, Any]:
    """
    Emergency stop: close all Tier-1 agent workspaces, destroy all Tier-2 sandboxes,
    and reap all CUA sessions. Never touches any user workspace or user window.
    """
    _mark_stop_all()  # live bridges must not refill their pools behind this stop
    stop_pool()  # this process's pooled sandboxes (others are swept below)
    closed_ws = 0
    for ws in list_agent_workspaces():
        res = close_agent_workspace(ws["slot"])
        closed_ws += int(res.get("closed_windows") or 0)
    destroyed_sb = 0
    for sb in list_sandboxes(prune_dead=True, include_pooled=True, include_booting=True):
        destroy_sandbox(sb["name"])
        destroyed_sb += 1
    reaped = reap_sessions()
    publish_telemetry_snapshot()
    return {
        "ok": True,
        "closed_windows": closed_ws,
        "destroyed_sandboxes": destroyed_sb,
        "reaped_sessions": int(reaped.get("ended") or 0),
    }


def collect_status(router: DecisionRouter | None = None) -> dict[str, Any]:
    hydrate_desktop_env()
    daemon_online = False
    driver_version = ""
    plugin_ready = False
    protocol_version = 0
    total_dispatches = 0
    lanes: list[dict[str, Any]] = []
    active_sessions = 0

    if MAIN_SOCKET.exists():
        try:
            hr = cua_call("health_report", {"include": ["binary_version"]})
            daemon_online = True
            driver_version = str(hr.get("driver_version") or (hr.get("build") or {}).get("version") or "")
            ls = cua_call("list_sessions", {})
            active_sessions = len(ls.get("sessions") or [])
        except Exception:
            daemon_online = False

    try:
        plugin = hypr_json(["cua:status"])
        if isinstance(plugin, dict):
            plugin_ready = bool(plugin.get("configured") and (plugin.get("abi") or {}).get("match", False))
            inp = plugin.get("input") or {}
            protocol_version = int(inp.get("protocol") or 0)
            total_dispatches = int(inp.get("dispatches") or 0)
            for idx, lane in enumerate(inp.get("lanes") or []):
                lanes.append(
                    {
                        "id": int(lane.get("lane", idx)),
                        "seat": f"Cua-Agent-{idx + 1}",
                        "reserved": bool(lane.get("reserved")),
                        "lease_active": bool(lane.get("lease_active")),
                        "dispatches": int(lane.get("dispatches") or 0),
                    }
                )
    except Exception:
        pass

    workspaces = list_agent_workspaces()
    all_sb = list_sandboxes(prune_dead=True, include_pooled=True)
    sandboxes = [
        {
            "name": sb["name"],
            "host_workspace": sb.get("host_workspace", f"name:cua-sb-{sb['name']}"),
            "width": sb.get("width", 1280),
            "height": sb.get("height", 800),
            "has_x11": bool(sb.get("x11_socket")),
        }
        for sb in all_sb
        if not sb.get("pooled")
    ]
    pooled = [sb for sb in all_sb if sb.get("pooled")]

    r = router or DecisionRouter()
    dstatus = r.status()

    return {
        "daemon": {
            "online": daemon_online,
            "plugin_ready": plugin_ready,
            "driver_version": driver_version,
            "protocol_version": protocol_version,
            "total_dispatches": total_dispatches,
            "lanes": lanes,
            "active_sessions": active_sessions,
        },
        "workspaces": workspaces,
        "sandboxes": sandboxes,
        "pool": {
            "pooled_idle_sandboxes": len(pooled),
            "note": "idle pre-booted sandboxes; not active agents",
            **(({"owner": _POOL.snapshot()}) if _POOL is not None else {}),
        },
        "decider": dstatus,
    }


def publish_telemetry_snapshot(router: DecisionRouter | None = None) -> dict[str, Any]:
    st = collect_status(router)
    dec = st["decider"]
    backends_avail = {k: bool(v.get("available")) for k, v in (dec.get("backends") or {}).items()}
    return update_runtime_snapshot(
        daemon=st["daemon"],
        workspaces=st["workspaces"],
        sandboxes=st["sandboxes"],
        pool=st.get("pool"),
        decider_meta={
            "mode": dec.get("mode", "hybrid"),
            "active_backend": dec.get("active_primary", "local-heuristic"),
            "active_model": dec.get("active_model", ""),
            "backends_available": backends_avail,
        },
    )


# ---- debounced background telemetry -------------------------------------------
# A snapshot costs several subprocesses (health, sessions, plugin status); doing one inline
# after every launch added ~100 ms to each call. The worker coalesces requests into one
# publish a short while later, off the caller's path. Shutdown paths publish synchronously.

_TELEM_EVENT = threading.Event()
_TELEM_THREAD: threading.Thread | None = None
_TELEM_LOCK = threading.Lock()
_TELEM_DEBOUNCE_SEC = 0.4
_TELEM_ROUTER: DecisionRouter | None = None


def _telemetry_worker() -> None:
    _TLS.no_driver = True
    while True:
        _TELEM_EVENT.wait()
        time.sleep(_TELEM_DEBOUNCE_SEC)
        _TELEM_EVENT.clear()
        try:
            publish_telemetry_snapshot(_TELEM_ROUTER)
        except Exception:
            pass


def request_telemetry_publish(router: DecisionRouter | None = None) -> None:
    global _TELEM_THREAD, _TELEM_ROUTER
    if router is not None:
        _TELEM_ROUTER = router
    with _TELEM_LOCK:
        if _TELEM_THREAD is None or not _TELEM_THREAD.is_alive():
            _TELEM_THREAD = threading.Thread(target=_telemetry_worker, name="cua-telemetry", daemon=True)
            _TELEM_THREAD.start()
    _TELEM_EVENT.set()
