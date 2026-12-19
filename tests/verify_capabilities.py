#!/usr/bin/env python3
"""
Empirical verification of omarchy-agent-cua capability claims (a)-(e):

  (a) Non-disruption during Tier-1 and Tier-2 runs:
      Samples `hyprctl activewindow -j`, `hyprctl monitors -j`, and
      `hyprctl cursorpos` before, continuously during, and after live runs.
  (b) Foreground takeover refusal on main desktop:
      Verifies `bring_to_front`, `escalate_session`, and
      `delivery_mode="foreground"` are blocked by `omarchy-cua-mcp`.
  (c) Idle CPU measurement over `--idle-seconds` (default 60s) with no agents:
      Measures `cua-driver.service` CPU% via systemd CPUUsageNSec + /proc/<pid>/stat,
      verifies zero `plugin-helper.py` polling spawns and zero telemetry.json writes
      while idle, and records host `quickshell` process CPU% (noting it hosts the
      entire desktop shell).
  (d) Zero remote network activity in `hybrid` mode with no API key:
      Instruments `socket.create_connection` / `socket.socket.connect` across both
      bypass and escalation (ambiguous) prompts with no API key configured and
      verifies zero non-loopback connection attempts.
  (e) Cleanup leaves no leftover workspaces, sandboxes, sessions, or runtime dirs. Run with the
      warm pool filled and the bridge still alive, so stop-all must also remove pooled sandboxes.
  (f) Warm-pool cost: PSS memory and idle CPU of one idle pooled sandbox, pool on vs off, and
      proof that pooled sandboxes are not reported as active agents.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from engine.config import DEFAULT_CONFIG, TELEMETRY_FILE, deep_merge, save_config
from engine.decision_models import BENCHMARK_CASES, DecisionRouter
from engine.workspace_mgr import SB_RT_ROOT, SANDBOX_STATE_DIR
from tests.e2e_benchmark import (
    DARK_CANVAS_APP,
    GTK4_STUDIO_APP,
    QT6_APP,
    McpClient,
    hypr_snapshot,
    run_dark_canvas_ocr_case,
    run_qt6_sandbox_case,
)


def _proc_cpu_sec(pid: int) -> float | None:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        rparen = raw.rfind(")")
        fields = raw[rparen + 2 :].split()
        utime = int(fields[11])
        stime = int(fields[12])
        hz = os.sysconf(os.sysconf_names["SC_CLK_TCK"])
        return (utime + stime) / float(hz)
    except Exception:
        return None


def _systemd_cpu_nsec(unit: str) -> int | None:
    try:
        out = subprocess.check_output(
            ["systemctl", "--user", "show", unit, "-p", "CPUUsageNSec", "--value"],
            text=True,
        ).strip()
        return int(out) if out.isdigit() else None
    except Exception:
        return None


def _systemd_main_pid(unit: str) -> int | None:
    try:
        out = subprocess.check_output(
            ["systemctl", "--user", "show", unit, "-p", "MainPID", "--value"],
            text=True,
        ).strip()
        pid = int(out)
        return pid if pid > 0 else None
    except Exception:
        return None


def _clients_snapshot() -> list[dict[str, Any]]:
    try:
        clients = json.loads(subprocess.check_output(["hyprctl", "-j", "clients"], text=True))
    except Exception:
        return []
    out: list[dict[str, Any]] = []
    for c in clients:
        ws = c.get("workspace") or {}
        out.append(
            {
                "address": c.get("address"),
                "pid": c.get("pid"),
                "class": c.get("class") or "",
                "title": c.get("title") or "",
                "ws_name": str(ws.get("name") or ""),
            }
        )
    return out


def check_a_non_disruption() -> dict[str, Any]:
    """Sample Hyprland focus, active workspaces per monitor, clients, and cursorpos before/during/after Tier-1 & Tier-2."""
    before = hypr_snapshot()
    samples: list[dict[str, Any]] = []
    agent_titles = {"Dark Canvas OCR Benchmark", "Qt6 Sandbox Exporter", "Agent Studio Benchmark"}
    agent_on_visible_ws = 0
    agent_window_focused = 0
    stop_ev = threading.Event()

    def sampler() -> None:
        nonlocal agent_on_visible_ws, agent_window_focused
        while not stop_ev.is_set():
            try:
                snap = hypr_snapshot()
                w = json.loads(subprocess.check_output(["hyprctl", "-j", "activewindow"], text=True))
                snap["activewindow_title"] = str(w.get("title") or "")
                snap["activewindow_class"] = str(w.get("class") or "")
                visible_ws = set((snap.get("monitors_active_ws") or {}).values())
                if snap["activewindow_title"] in agent_titles or str(snap.get("activewindow_workspace_name") or "").startswith("cua-"):
                    agent_window_focused += 1
                for cl in _clients_snapshot():
                    if cl["title"] in agent_titles and cl["ws_name"] in visible_ws:
                        agent_on_visible_ws += 1
                samples.append(snap)
            except Exception:
                pass
            time.sleep(0.1)

    t = threading.Thread(target=sampler, daemon=True)
    t.start()
    try:
        with tempfile.TemporaryDirectory() as td_str:
            td = Path(td_str)
            canvas_p = str(td / "dark_canvas.py")
            qt_p = str(td / "qt_app.py")
            Path(canvas_p).write_text(DARK_CANVAS_APP, encoding="utf-8")
            Path(qt_p).write_text(QT6_APP, encoding="utf-8")
            t1_res = run_dark_canvas_ocr_case("local-heuristic", canvas_p, "cap-t1", td)
            t2_res = run_qt6_sandbox_case("local-heuristic", qt_p, "cap-t2", td)
    finally:
        stop_ev.set()
        t.join(timeout=3)

    after = hypr_snapshot()

    all_snaps = [before, *samples, after]
    activewindow_changes = sum(1 for s in all_snaps if s["activewindow_address"] != before["activewindow_address"])
    monitors_ws_changes = sum(1 for s in all_snaps if s["monitors_active_ws"] != before["monitors_active_ws"])
    cursorpos_changes = sum(1 for s in all_snaps if s["cursorpos"] != before["cursorpos"])
    any_cua_ws_focused = any(
        str(ws or "").startswith("cua-")
        for s in all_snaps
        for ws in (s.get("monitors_active_ws") or {}).values()
    )
    any_cua_active_ws = any(
        str(s.get("activewindow_workspace_name") or "").startswith("cua-")
        for s in all_snaps
    )

    agent_non_disruption = (
        not any_cua_ws_focused
        and not any_cua_active_ws
        and agent_window_focused == 0
        and agent_on_visible_ws == 0
    )
    strict_pass = (
        activewindow_changes == 0
        and monitors_ws_changes == 0
        and cursorpos_changes == 0
        and agent_non_disruption
    )
    return {
        "pass": bool(agent_non_disruption and t1_res.get("ok") and t2_res.get("ok")),
        "strict_desktop_unchanged": strict_pass,
        "agent_non_disruption": agent_non_disruption,
        "agent_workspace_never_focused": not (any_cua_ws_focused or any_cua_active_ws),
        "agent_window_focused_samples": agent_window_focused,
        "agent_on_visible_workspace_samples": agent_on_visible_ws,
        "samples_collected": len(samples),
        "activewindow_changes": activewindow_changes,
        "monitors_active_ws_changes": monitors_ws_changes,
        "cursorpos_changes": cursorpos_changes,
        "tier1_ok": bool(t1_res.get("ok")),
        "tier2_ok": bool(t2_res.get("ok")),
    }


def check_b_foreground_refusal() -> dict[str, Any]:
    """Verify bring_to_front, escalate_session, and delivery_mode=foreground are refused on main desktop."""
    cli = McpClient()
    try:
        r_btf = cli.call("bring_to_front", {"pid": 1, "window_id": 1})
        r_esc = cli.call("escalate_session", {"session": "test-session"})
        r_fg = cli.call("click", {"pid": 1, "window_id": 1, "x": 10, "y": 10, "delivery_mode": "foreground"})

        def _summary(res: dict[str, Any]) -> dict[str, Any]:
            txt = " ".join(c.get("text", "") for c in (res.get("content") or []) if c.get("type") == "text")
            return {"isError": bool(res.get("isError")), "message": txt[:200]}

        s_btf, s_esc, s_fg = _summary(r_btf), _summary(r_esc), _summary(r_fg)
        passed = (
            s_btf["isError"] and "Blocked `bring_to_front`" in s_btf["message"]
            and s_esc["isError"] and "Blocked `escalate_session`" in s_esc["message"]
            and s_fg["isError"] and "Blocked `delivery_mode='foreground'`" in s_fg["message"]
        )
        return {
            "pass": passed,
            "bring_to_front": s_btf,
            "escalate_session": s_esc,
            "delivery_mode_foreground": s_fg,
        }
    finally:
        cli.close()


def check_c_idle_cpu(idle_seconds: int = 60) -> dict[str, Any]:
    """Measure idle CPU of cua-driver.service, plugin-helper activity, and quickshell over N seconds."""
    # Ensure zero active workloads before measuring
    subprocess.run([str(REPO_ROOT / "bin/omarchy-agent-cua"), "stop-all"], capture_output=True, text=True)
    time.sleep(1.0)
    st_before = json.loads(subprocess.check_output([str(REPO_ROOT / "bin/omarchy-agent-cua"), "status"], text=True))

    cua_pid = _systemd_main_pid("cua-driver.service")
    qs_pids = [
        int(p)
        for p in subprocess.run(["pgrep", "-x", "quickshell"], capture_output=True, text=True).stdout.split()
        if p.isdigit()
    ]
    qs_pid = qs_pids[0] if qs_pids else None

    cua_ns_0 = _systemd_cpu_nsec("cua-driver.service")
    cua_proc_0 = _proc_cpu_sec(cua_pid) if cua_pid else None
    qs_proc_0 = _proc_cpu_sec(qs_pid) if qs_pid else None
    tel_mtime_0 = TELEMETRY_FILE.stat().st_mtime_ns if TELEMETRY_FILE.exists() else None

    helper_seen = 0
    t0 = time.monotonic()
    deadline = t0 + idle_seconds
    while time.monotonic() < deadline:
        p = subprocess.run(["pgrep", "-f", "plugin-helper.py"], capture_output=True, text=True)
        if p.returncode == 0 and p.stdout.strip():
            helper_seen += 1
        time.sleep(0.5)
    elapsed = time.monotonic() - t0

    cua_ns_1 = _systemd_cpu_nsec("cua-driver.service")
    cua_proc_1 = _proc_cpu_sec(cua_pid) if cua_pid else None
    qs_proc_1 = _proc_cpu_sec(qs_pid) if qs_pid else None
    tel_mtime_1 = TELEMETRY_FILE.stat().st_mtime_ns if TELEMETRY_FILE.exists() else None

    cua_cpu_sec_sd = ((cua_ns_1 - cua_ns_0) / 1e9) if (cua_ns_0 is not None and cua_ns_1 is not None) else None
    cua_cpu_pct_sd = round((cua_cpu_sec_sd / elapsed) * 100.0, 4) if cua_cpu_sec_sd is not None else None
    cua_cpu_sec_proc = (cua_proc_1 - cua_proc_0) if (cua_proc_0 is not None and cua_proc_1 is not None) else None
    cua_cpu_pct_proc = round((cua_cpu_sec_proc / elapsed) * 100.0, 4) if cua_cpu_sec_proc is not None else None

    qs_cpu_sec = (qs_proc_1 - qs_proc_0) if (qs_proc_0 is not None and qs_proc_1 is not None) else None
    qs_cpu_pct = round((qs_cpu_sec / elapsed) * 100.0, 3) if qs_cpu_sec is not None else None

    bar_src = (REPO_ROOT / "BarWidget.qml").read_text(encoding="utf-8")
    uses_watched_file = "Commons.WatchedFile" in bar_src
    active_only_timer = "running: root.previewMode === \"\" && (root.opened || root.activeWorkloadCount > 0)" in bar_src

    return {
        "pass": bool(
            helper_seen == 0
            and tel_mtime_0 == tel_mtime_1
            and uses_watched_file
            and active_only_timer
            and cua_cpu_pct_sd is not None
        ),
        "window_sec": round(elapsed, 2),
        "idle_workloads_before": {
            "workspaces": len(st_before.get("workspaces") or []),
            "sandboxes": len(st_before.get("sandboxes") or []),
            "active_sessions": (st_before.get("daemon") or {}).get("active_sessions", 0),
        },
        "cua_driver_service": {
            "pid": cua_pid,
            "systemd_cpu_sec": round(cua_cpu_sec_sd, 4) if cua_cpu_sec_sd is not None else None,
            "systemd_avg_cpu_pct": cua_cpu_pct_sd,
            "proc_cpu_sec": round(cua_cpu_sec_proc, 4) if cua_cpu_sec_proc is not None else None,
            "proc_avg_cpu_pct": cua_cpu_pct_proc,
        },
        "bar_plugin_idle_path": {
            "uses_watched_file": uses_watched_file,
            "active_only_timer_stopped_when_idle": active_only_timer,
            "plugin_helper_spawns_observed": helper_seen,
            "telemetry_file_unchanged": tel_mtime_0 == tel_mtime_1,
            "quickshell_host_pid": qs_pid,
            "quickshell_host_avg_cpu_pct": qs_cpu_pct,
            "note": "quickshell_host_avg_cpu_pct is the entire Omarchy desktop shell process (all bar widgets/panels), not isolated to Agent CUA.",
        },
    }


def _is_loopback_host(host: str) -> bool:
    h = (host or "").strip().lower()
    if h in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def check_d_no_remote_without_key() -> dict[str, Any]:
    """Verify hybrid mode sends zero remote traffic when no API key is configured."""
    attempts: list[dict[str, Any]] = []
    orig_create_conn = socket.create_connection
    orig_connect = socket.socket.connect

    def tracked_create_conn(address, *args, **kwargs):
        host, port = address[0], address[1]
        attempts.append({"via": "create_connection", "host": str(host), "port": int(port), "loopback": _is_loopback_host(str(host))})
        return orig_create_conn(address, *args, **kwargs)

    def tracked_connect(self, address):
        if isinstance(address, tuple) and len(address) >= 2:
            host, port = address[0], address[1]
            attempts.append({"via": "socket.connect", "host": str(host), "port": int(port), "loopback": _is_loopback_host(str(host))})
        return orig_connect(self, address)

    saved_env = {k: os.environ.pop(k, None) for k in ("TYPESAFE_API_KEY", "OMARCHY_CUA_TYPESAFE_KEY_FILE", "OPENAI_API_KEY")}
    import engine.config as cfg_mod
    orig_default_key = cfg_mod.DEFAULT_TYPESAFE_KEY_FILE
    try:
        with tempfile.TemporaryDirectory() as td:
            # Point default key file to a non-existent path inside td
            cfg_mod.DEFAULT_TYPESAFE_KEY_FILE = Path(td) / "nonexistent-key"
            cfg_path = Path(td) / "config.json"
            cfg = deep_merge(
                DEFAULT_CONFIG,
                {
                    "decider": {
                        "mode": "hybrid",
                        "primary": "auto",
                        "fallback_chain": ["typesafe-jev", "ollama", "openai-compat", "local-heuristic"],
                    }
                },
            )
            save_config(cfg, cfg_path)
            router = DecisionRouter(config_path=cfg_path)

            socket.create_connection = tracked_create_conn  # type: ignore[assignment]
            socket.socket.connect = tracked_connect  # type: ignore[assignment]
            try:
                # 1. Clear bypass case
                r_easy = router.evaluate(BENCHMARK_CASES[0]["state"], BENCHMARK_CASES[0]["questions"], use_cache=False)
                # 2. Ambiguous case that misses Stage-0 bypass and walks fallback chain
                r_hard = router.evaluate(BENCHMARK_CASES[-1]["state"], BENCHMARK_CASES[-1]["questions"], use_cache=False)
            finally:
                socket.create_connection = orig_create_conn  # type: ignore[assignment]
                socket.socket.connect = orig_connect  # type: ignore[assignment]
    finally:
        cfg_mod.DEFAULT_TYPESAFE_KEY_FILE = orig_default_key
        for k, v in saved_env.items():
            if v is not None:
                os.environ[k] = v

    remote_attempts = [a for a in attempts if not a["loopback"]]
    loopback_attempts = [a for a in attempts if a["loopback"]]
    return {
        "pass": len(remote_attempts) == 0 and r_easy.get("backend") == "local-heuristic" and r_hard.get("backend") == "local-heuristic",
        "remote_connection_attempts": remote_attempts,
        "loopback_probe_attempts": loopback_attempts,
        "easy_case_backend": r_easy.get("backend"),
        "easy_case_bypassed": r_easy.get("bypassed"),
        "hard_case_backend": r_hard.get("backend"),
        "hard_case_failover": r_hard.get("failover"),
        "hard_case_failover_reasons": r_hard.get("failover_reasons"),
    }


def _wait_pool_ready(cli: McpClient, want: int = 1, timeout: float = 25.0) -> dict[str, Any]:
    end = time.monotonic() + timeout
    st: dict[str, Any] = {}
    while time.monotonic() < end:
        st = cli.call("cua_status", {}).get("structuredContent") or {}
        if int((st.get("pool") or {}).get("pooled_idle_sandboxes") or 0) >= want:
            return st
        time.sleep(0.5)
    return st


def check_e_cleanup() -> dict[str, Any]:
    """Launch Tier-1 + Tier-2 workloads plus a pooled sandbox, stop-all with the bridge alive, verify zero leftovers."""
    cli = McpClient()
    st_mid: dict[str, Any] = {}
    with tempfile.TemporaryDirectory() as td_str:
        td = Path(td_str)
        gtk_p = str(td / "gtk_studio.py")
        Path(gtk_p).write_text(GTK4_STUDIO_APP, encoding="utf-8")
        try:
            cli.call("cua_launch_app", {"app": f"python3 {gtk_p}", "slot": "cap-clean-t1"})
            cli.call("cua_sandbox_create", {"name": "cap-clean-t2", "width": 800, "height": 500})
            st_mid = _wait_pool_ready(cli)  # the pool refills once the bridge has been idle for a moment
            stop_out = json.loads(subprocess.check_output([str(REPO_ROOT / "bin/omarchy-agent-cua"), "stop-all"], text=True))
            time.sleep(0.3)
            st_after = json.loads(subprocess.check_output([str(REPO_ROOT / "bin/omarchy-agent-cua"), "status"], text=True))
        finally:
            cli.close()
    time.sleep(0.5)
    st_closed = json.loads(subprocess.check_output([str(REPO_ROOT / "bin/omarchy-agent-cua"), "status"], text=True))
    hypr_ws = json.loads(subprocess.check_output(["hyprctl", "-j", "workspaces"], text=True))
    leftover_cua_ws = [w.get("name") for w in hypr_ws if str(w.get("name") or "").startswith("cua-")]
    leftover_sb_json = [p.name for p in SANDBOX_STATE_DIR.glob("*.json")] if SANDBOX_STATE_DIR.is_dir() else []
    leftover_rt_dirs = [p.name for p in SB_RT_ROOT.iterdir()] if SB_RT_ROOT.is_dir() else []

    passed = (
        len(st_after.get("workspaces") or []) == 0
        and len(st_after.get("sandboxes") or []) == 0
        and int((st_after.get("pool") or {}).get("pooled_idle_sandboxes") or 0) == 0
        and int((st_after.get("daemon") or {}).get("active_sessions") or 0) == 0
        and len(st_closed.get("sandboxes") or []) == 0
        and int((st_closed.get("pool") or {}).get("pooled_idle_sandboxes") or 0) == 0
        and len(leftover_cua_ws) == 0
        and len(leftover_sb_json) == 0
        and len(leftover_rt_dirs) == 0
    )
    return {
        "pass": passed,
        "mid_workloads": {
            "workspaces": len(st_mid.get("workspaces") or []),
            "active_sandboxes": len(st_mid.get("sandboxes") or []),
            "pooled_idle_sandboxes": int((st_mid.get("pool") or {}).get("pooled_idle_sandboxes") or 0),
            "pooled_listed_as_active_agent": any(str(x.get("name", "")).startswith("pool-") for x in (st_mid.get("sandboxes") or [])),
        },
        "stop_all_output": stop_out,
        "after_status_counts": {
            "workspaces": len(st_after.get("workspaces") or []),
            "sandboxes": len(st_after.get("sandboxes") or []),
            "pooled_idle_sandboxes": int((st_after.get("pool") or {}).get("pooled_idle_sandboxes") or 0),
            "active_sessions": int((st_after.get("daemon") or {}).get("active_sessions") or 0),
        },
        "after_bridge_exit_counts": {
            "sandboxes": len(st_closed.get("sandboxes") or []),
            "pooled_idle_sandboxes": int((st_closed.get("pool") or {}).get("pooled_idle_sandboxes") or 0),
        },
        "leftover_hypr_cua_workspaces": leftover_cua_ws,
        "leftover_sandbox_state_files": leftover_sb_json,
        "leftover_sandbox_runtime_dirs": leftover_rt_dirs,
    }


def _pss_kb(pid: int) -> int:
    try:
        for line in Path(f"/proc/{pid}/smaps_rollup").read_text(encoding="utf-8").splitlines():
            if line.startswith("Pss:"):
                return int(line.split()[1])
    except Exception:
        pass
    return 0


def _sandbox_pids(meta: dict[str, Any]) -> set[int]:
    """Every process of one sandbox: its compositor group, daemons, and anything under its runtime dir."""
    rt = str(meta.get("runtime_dir") or "")
    pg = int(meta.get("pgid") or 0)
    pids: set[int] = set()
    for line in subprocess.check_output(["ps", "-eo", "pid=,pgid=,sid=,args="], text=True).splitlines():
        parts = line.split(None, 3)
        if len(parts) < 3:
            continue
        pid, pgid, sid = int(parts[0]), int(parts[1]), int(parts[2])
        args = parts[3] if len(parts) > 3 else ""
        if (pg and (pgid == pg or sid == pg)) or (rt and rt in args):
            pids.add(pid)
    for k in ("wl_daemon_pid", "x11_daemon_pid"):
        if meta.get(k):
            pids.add(int(meta[k]))
    return {p for p in pids if Path(f"/proc/{p}").exists()}


def _measure_pids(pids: set[int], seconds: float) -> dict[str, Any]:
    c0 = {p: _proc_cpu_sec(p) or 0.0 for p in pids}
    t0 = time.monotonic()
    time.sleep(seconds)
    dt = time.monotonic() - t0
    c1 = {p: _proc_cpu_sec(p) or 0.0 for p in pids}
    cpu_pct = sum(max(0.0, c1[p] - c0[p]) for p in pids) / dt * 100.0
    return {
        "processes": len(pids),
        "pss_mb": round(sum(_pss_kb(p) for p in pids) / 1024.0, 1),
        "idle_cpu_pct_of_one_core": round(cpu_pct, 2),
        "seconds": round(dt, 1),
    }


def check_f_pool_cost(seconds: int = 30) -> dict[str, Any]:
    """Idle cost of one pooled sandbox (pool on) against nothing (pool off), measured on the pooled processes."""
    seconds = max(5, min(60, int(seconds)))
    out: dict[str, Any] = {}
    # Pool OFF: nothing may be booted in the background, however long the bridge sits idle after sandbox use.
    cli = McpClient(extra_env={"OMARCHY_CUA_POOL_SIZE": "0"})
    try:
        cli.call("cua_sandbox_create", {"name": "cap-pool-off"})
        cli.call("cua_sandbox_destroy", {"name": "cap-pool-off"})
        time.sleep(3.5)
        st = cli.call("cua_status", {}).get("structuredContent") or {}
        out["pool_off"] = {
            "pooled_idle_sandboxes": int((st.get("pool") or {}).get("pooled_idle_sandboxes") or 0),
            "sandbox_dirs_on_disk": len(list(SB_RT_ROOT.iterdir())) if SB_RT_ROOT.is_dir() else 0,
            "bridge_process": _measure_pids({cli.proc.pid}, 5),
        }
    finally:
        cli.close()
    # Pool ON (default): one sandbox use arms it, it refills in the background while the bridge idles.
    cli = McpClient()
    try:
        cli.call("cua_sandbox_create", {"name": "cap-pool-on"})
        cli.call("cua_sandbox_destroy", {"name": "cap-pool-on"})
        st = _wait_pool_ready(cli)
        pooled = [m for m in (json.loads(p.read_text()) for p in SANDBOX_STATE_DIR.glob("pool-*.json")) if m.get("pooled")]
        time.sleep(1.0)
        pool_proc = _sandbox_pids(pooled[0]) if pooled else set()
        out["pool_on"] = {
            "pooled_idle_sandboxes": int((st.get("pool") or {}).get("pooled_idle_sandboxes") or 0),
            "listed_as_active_agent": any(str(x.get("name", "")).startswith("pool-") for x in (st.get("sandboxes") or [])),
            "one_pooled_sandbox": _measure_pids(pool_proc, seconds),
            "bridge_process": _measure_pids({cli.proc.pid}, 5),
            "workspaces_visible_to_user": len(st.get("workspaces") or []),
        }
    finally:
        cli.close()
    time.sleep(0.5)
    out["after_bridge_exit_pooled_files"] = [p.name for p in SANDBOX_STATE_DIR.glob("pool-*.json")]
    out["pass"] = (
        out["pool_off"]["pooled_idle_sandboxes"] == 0
        and out["pool_off"]["sandbox_dirs_on_disk"] == 0
        and out["pool_on"]["pooled_idle_sandboxes"] >= 1
        and not out["pool_on"]["listed_as_active_agent"]
        and not out["after_bridge_exit_pooled_files"]
    )
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="Verify omarchy-agent-cua capability claims (a)-(e).")
    ap.add_argument("--idle-seconds", type=int, default=60, help="Duration for idle CPU measurement (default 60s).")
    ap.add_argument("--out", default=None, help="Optional JSON output file.")
    args = ap.parse_args()

    out: dict[str, Any] = {"timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
    print("[cap (a)] Checking non-disruption invariant during Tier-1 + Tier-2...", flush=True)
    out["a_non_disruption"] = check_a_non_disruption()
    print("[cap (b)] Checking foreground takeover refusal on main desktop...", flush=True)
    out["b_foreground_refusal"] = check_b_foreground_refusal()
    print("[cap (d)] Checking zero remote network activity without API key...", flush=True)
    out["d_no_remote_without_key"] = check_d_no_remote_without_key()
    print("[cap (e)] Checking full cleanup leaves zero leftovers...", flush=True)
    out["e_cleanup"] = check_e_cleanup()
    print("[cap (f)] Measuring warm-pool idle cost (pool on vs off)...", flush=True)
    out["f_pool_cost"] = check_f_pool_cost(min(args.idle_seconds, 30))
    # Let teardown telemetry from the previous checks (debounced publishes) land
    # before the idle window opens; the idle check itself stays strict.
    _quiet_deadline = time.monotonic() + 20
    while time.monotonic() < _quiet_deadline:
        try:
            if time.time() - TELEMETRY_FILE.stat().st_mtime > 4.0:
                break
        except OSError:
            break
        time.sleep(0.5)
    print(f"[cap (c)] Measuring idle CPU over {args.idle_seconds}s with no agents running...", flush=True)
    out["c_idle_cpu"] = check_c_idle_cpu(args.idle_seconds)

    if args.out:
        p = Path(args.out)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
        print(f"Saved capability verification report to {p}", flush=True)

    print(json.dumps(out, indent=2))
    all_ok = all(v.get("pass") for k, v in out.items() if isinstance(v, dict) and "pass" in v)
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
