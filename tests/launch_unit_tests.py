"""Unit tests for the launch fast paths: warm pool lifecycle, IPC client, gates and readiness.

Everything runs against fakes (a fake clock, fake boot/destroy functions, a fake Unix socket
standing in for Hyprland), so no compositor, driver or GUI is needed.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from engine import hypr_ipc, workspace_mgr as wm
from engine.cua_loop import SystemOneEngine
from engine.gate import FileGate, GateTimeout
from engine.load import MAX_SCALE, scale_for_ratio
from engine.sandbox_pool import WarmPool


class FakeClock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t

    def advance(self, s: float) -> None:
        self.t += s


class FakeSandboxes:
    """Records boots and destroys; every boot yields a distinct, alive sandbox."""

    def __init__(self) -> None:
        self.booted: list[dict[str, Any]] = []
        self.destroyed: list[str] = []
        self.dead: set[str] = set()
        self.fail_next = False

    def boot(self) -> dict[str, Any]:
        if self.fail_next:
            self.fail_next = False
            raise RuntimeError("boot failed")
        meta = {"name": f"pool-{len(self.booted)}", "pooled": True}
        self.booted.append(meta)
        return meta

    def destroy(self, meta: dict[str, Any]) -> None:
        self.destroyed.append(meta["name"])

    def alive(self, meta: dict[str, Any]) -> bool:
        return meta["name"] not in self.dead

    def live(self) -> list[str]:
        return [m["name"] for m in self.booted if m["name"] not in self.destroyed]


def make_pool(fake: FakeSandboxes, clock: FakeClock, **kw: Any) -> WarmPool:
    args: dict[str, Any] = dict(
        size=1,
        boot_fn=fake.boot,
        destroy_fn=fake.destroy,
        alive_fn=fake.alive,
        idle_timeout_sec=300.0,
        refill_idle_sec=1.0,
        clock=clock,
    )
    args.update(kw)
    return WarmPool(**args)


class TestWarmPoolLifecycle(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.fake = FakeSandboxes()

    def test_lazy_pool_boots_nothing_until_sandbox_demand(self) -> None:
        pool = make_pool(self.fake, self.clock)
        self.clock.advance(60)
        self.assertEqual(pool.tick(), "disarmed")
        self.assertEqual(self.fake.booted, [])
        pool.arm()
        self.clock.advance(2)
        self.assertEqual(pool.tick(), "booted")
        self.assertEqual(len(self.fake.booted), 1)

    def test_size_zero_disables_the_pool(self) -> None:
        pool = make_pool(self.fake, self.clock, size=0)
        pool.arm()
        self.clock.advance(5)
        self.assertEqual(pool.tick(), "closed")
        self.assertIsNone(pool.acquire(wait_sec=1.0))
        self.assertEqual(self.fake.booted, [])

    def test_refill_never_competes_with_a_call_in_flight_or_a_recent_one(self) -> None:
        pool = make_pool(self.fake, self.clock)
        pool.arm()
        pool.begin_call()
        self.clock.advance(30)
        self.assertEqual(pool.tick(), "busy")
        pool.end_call()
        self.clock.advance(0.5)  # finished only 0.5 s ago, refill_idle_sec is 1.0
        self.assertEqual(pool.tick(), "busy")
        self.clock.advance(0.6)
        self.assertEqual(pool.tick(), "booted")
        self.assertEqual(len(self.fake.booted), 1)

    def test_handout_then_background_refill(self) -> None:
        pool = make_pool(self.fake, self.clock)
        pool.arm()
        self.clock.advance(2)
        pool.tick()
        got = pool.acquire()
        self.assertEqual(got["name"], "pool-0")
        self.assertEqual(pool.snapshot()["ready"], 0)
        self.clock.advance(2)
        self.assertEqual(pool.tick(), "booted")
        self.assertEqual(pool.snapshot()["ready"], 1)
        self.assertEqual(pool.stats.handed_out, 1)

    def test_pool_never_exceeds_its_size(self) -> None:
        pool = make_pool(self.fake, self.clock, size=2)
        pool.arm()
        for _ in range(6):
            self.clock.advance(2)
            pool.tick()
        self.assertEqual(len(self.fake.booted), 2)
        self.assertEqual(pool.tick(), "full")

    def test_idle_timeout_destroys_pooled_sandbox_and_disarms_without_churn(self) -> None:
        pool = make_pool(self.fake, self.clock, idle_timeout_sec=300.0)
        pool.arm()
        self.clock.advance(2)
        pool.tick()
        self.clock.advance(301)
        self.assertEqual(pool.tick(), "expired")
        self.assertEqual(self.fake.destroyed, ["pool-0"])
        # Demand has also lapsed: it must not boot a replacement forever.
        for _ in range(5):
            self.clock.advance(10)
            self.assertEqual(pool.tick(), "disarmed")
        self.assertEqual(len(self.fake.booted), 1)

    def test_stop_all_revokes_demand_so_a_live_bridge_does_not_refill(self) -> None:
        stopped = {"at": 0.0}
        wall = {"t": 100.0}
        pool = make_pool(self.fake, self.clock, wall_clock=lambda: wall["t"], revoked_fn=lambda armed: stopped["at"] > armed)
        pool.arm()
        self.clock.advance(2)
        pool.tick()
        self.assertEqual(len(self.fake.booted), 1)
        pool.acquire()  # hand it out; the pool would normally refill now
        stopped["at"] = 150.0  # `stop-all` ran after the last demand
        self.clock.advance(2)
        self.assertEqual(pool.tick(), "revoked")
        self.clock.advance(2)
        self.assertEqual(pool.tick(), "disarmed")
        self.assertEqual(len(self.fake.booted), 1)
        wall["t"] = 200.0
        pool.arm()  # a new sandbox request after the stop re-arms it
        self.clock.advance(2)
        self.assertEqual(pool.tick(), "booted")

    def test_close_destroys_every_pooled_sandbox(self) -> None:
        pool = make_pool(self.fake, self.clock, size=2)
        pool.arm()
        for _ in range(4):
            self.clock.advance(2)
            pool.tick()
        self.assertEqual(len(self.fake.live()), 2)
        self.assertEqual(pool.close(), 2)
        self.assertEqual(self.fake.live(), [])
        self.assertEqual(pool.tick(), "closed")

    def test_close_while_a_boot_is_in_flight_does_not_leak_it(self) -> None:
        started, release = threading.Event(), threading.Event()

        def slow_boot() -> dict[str, Any]:
            started.set()
            release.wait(5)
            return self.fake.boot()

        pool = make_pool(self.fake, self.clock, boot_fn=slow_boot)
        pool.arm()
        self.clock.advance(2)
        t = threading.Thread(target=pool.tick)
        t.start()
        self.assertTrue(started.wait(2))
        closer = threading.Thread(target=pool.close)
        closer.start()
        time.sleep(0.05)
        release.set()
        t.join(3)
        closer.join(3)
        self.assertEqual(self.fake.live(), [])

    def test_acquire_waits_for_a_boot_in_flight(self) -> None:
        started, release = threading.Event(), threading.Event()

        def slow_boot() -> dict[str, Any]:
            started.set()
            release.wait(5)
            return self.fake.boot()

        pool = make_pool(self.fake, self.clock, boot_fn=slow_boot)
        pool.arm()
        self.clock.advance(2)
        t = threading.Thread(target=pool.tick)
        t.start()
        self.assertTrue(started.wait(2))
        threading.Timer(0.1, release.set).start()
        got = pool.acquire(wait_sec=3.0)
        t.join(3)
        self.assertIsNotNone(got)
        self.assertEqual(len(self.fake.booted), 1)  # reused the in-flight boot, did not start a second

    def test_dead_pooled_sandbox_is_discarded_not_handed_out(self) -> None:
        pool = make_pool(self.fake, self.clock)
        pool.arm()
        self.clock.advance(2)
        pool.tick()
        self.fake.dead.add("pool-0")
        self.assertIsNone(pool.acquire())
        self.assertIn("pool-0", self.fake.destroyed)
        self.assertEqual(pool.stats.discarded_dead, 1)

    def test_load_and_global_cap_gate_the_refill(self) -> None:
        busy = {"load": False, "cap": False}
        pool = make_pool(self.fake, self.clock, load_ok_fn=lambda: not busy["load"], capacity_ok_fn=lambda: not busy["cap"])
        pool.arm()
        self.clock.advance(2)
        busy["load"] = True
        self.assertEqual(pool.tick(), "load")
        busy["load"], busy["cap"] = False, True
        self.assertEqual(pool.tick(), "cap")
        busy["cap"] = False
        self.assertEqual(pool.tick(), "booted")

    def test_boot_failure_is_counted_and_retried_later(self) -> None:
        pool = make_pool(self.fake, self.clock)
        pool.arm()
        self.clock.advance(2)
        self.fake.fail_next = True
        pool.tick()
        self.assertEqual(pool.stats.boot_failures, 1)
        self.assertEqual(pool.snapshot()["ready"], 0)
        pool.tick()
        self.assertEqual(pool.snapshot()["ready"], 1)


class TestPooledSandboxMetaHandling(unittest.TestCase):
    """Pool entries must stay out of the 'active agents' lists and never leak when their owner dies."""

    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory()
        self.state = Path(self.td.name)
        self.patches = [
            mock.patch.object(wm, "SANDBOX_STATE_DIR", self.state),
            mock.patch.object(wm, "_sandbox_alive", lambda m: True),
        ]
        for p in self.patches:
            p.start()
        self.cleaned: list[str] = []
        self.p_clean = mock.patch.object(wm, "cleanup_sandbox_meta", lambda m, f=None: (self.cleaned.append(m["name"]), f.unlink() if f else None))
        self.p_clean.start()

    def tearDown(self) -> None:
        self.p_clean.stop()
        for p in self.patches:
            p.stop()
        self.td.cleanup()

    def _write(self, name: str, **extra: Any) -> None:
        (self.state / f"{name}.json").write_text(json.dumps({"name": name, "wl_socket": "/x", **extra}))

    def test_pooled_sandboxes_are_not_listed_as_active_by_default_callers(self) -> None:
        self._write("agent1")
        self._write("pool-aa", pooled=True, owner_pid=os.getpid())
        everything = {m["name"] for m in wm.list_sandboxes()}
        active = {m["name"] for m in wm.list_sandboxes(include_pooled=False)}
        self.assertEqual(everything, {"agent1", "pool-aa"})
        self.assertEqual(active, {"agent1"})
        self.assertEqual(wm.count_pooled(), 1)

    def test_pooled_sandbox_whose_owner_died_is_reaped(self) -> None:
        self._write("pool-dead", pooled=True, owner_pid=2**22 + 12345)
        self.assertEqual(wm.list_sandboxes(), [])
        self.assertEqual(self.cleaned, ["pool-dead"])

    def test_status_reports_pooled_apart_from_active_sandboxes(self) -> None:
        self._write("agent1")
        self._write("pool-aa", pooled=True, owner_pid=os.getpid())
        with mock.patch.object(wm, "hydrate_desktop_env"), mock.patch.object(wm, "list_agent_workspaces", return_value=[]), mock.patch.object(
            wm, "hypr_json", side_effect=RuntimeError("no hypr")
        ), mock.patch.object(wm, "MAIN_SOCKET", self.state / "none.sock"):
            router = mock.Mock()
            router.status.return_value = {"mode": "local-heuristic", "backends": {}}
            st = wm.collect_status(router)
        self.assertEqual([s["name"] for s in st["sandboxes"]], ["agent1"])
        self.assertEqual(st["pool"]["pooled_idle_sandboxes"], 1)

    def test_emergency_stop_all_destroys_pooled_sandboxes_too(self) -> None:
        self._write("agent1")
        self._write("pool-aa", pooled=True, owner_pid=os.getpid())
        destroyed: list[str] = []
        with mock.patch.object(wm, "list_agent_workspaces", return_value=[]), mock.patch.object(
            wm, "destroy_sandbox", side_effect=lambda n: destroyed.append(n) or {"ok": True}
        ), mock.patch.object(wm, "reap_sessions", return_value={"ended": 0}), mock.patch.object(wm, "publish_telemetry_snapshot"), mock.patch.object(
            wm, "stop_pool", return_value=0
        ) as stopper:
            wm.emergency_stop_all()
        self.assertEqual(sorted(destroyed), ["agent1", "pool-aa"])
        stopper.assert_called_once()

    def test_adopting_a_pooled_sandbox_refuses_one_that_ever_ran_an_app(self) -> None:
        meta = {"name": "pool-bb", "pooled": True, "owner_pid": os.getpid(), "width": 1280, "height": 800, "runtime_dir": "/x", "hypr_sig": "s", "wayland_display": "w", "dbus_address": "d"}
        self._write("pool-bb", **{k: v for k, v in meta.items() if k != "name"})
        with mock.patch.object(wm, "hypr_json", return_value=[{"address": "0x1"}]):
            self.assertIsNone(wm._adopt_pooled(meta, "mine", 1280, 800))
        self.assertTrue((self.state / "pool-bb.json").exists())  # untouched; caller destroys it

    def test_adopting_a_clean_pooled_sandbox_renames_and_resizes_it(self) -> None:
        meta = {"name": "pool-cc", "pooled": True, "owner_pid": os.getpid(), "width": 1280, "height": 800, "runtime_dir": "/x", "hypr_sig": "s", "wayland_display": "w", "dbus_address": "d"}
        self._write("pool-cc", **{k: v for k, v in meta.items() if k != "name"})
        calls: list[str] = []
        with mock.patch.object(wm, "hypr_json", return_value=[]), mock.patch.object(hypr_ipc, "eval_lua", side_effect=lambda p, c: calls.append(c)):
            out = wm._adopt_pooled(meta, "mine", 960, 640)
        self.assertEqual(out["name"], "mine")
        self.assertFalse(out["pooled"])
        self.assertNotIn("owner_pid", out)
        self.assertIn("960x640@60", calls[0])
        self.assertFalse((self.state / "pool-cc.json").exists())
        stored = json.loads((self.state / "mine.json").read_text())
        self.assertFalse(stored["pooled"])
        self.assertEqual((stored["width"], stored["height"]), (960, 640))

    def test_create_sandbox_hands_out_pooled_one_and_never_boots_cold(self) -> None:
        pooled = {"name": "pool-dd", "pooled": True, "owner_pid": os.getpid(), "width": 1280, "height": 800, "runtime_dir": "/x", "hypr_sig": "s", "wayland_display": "w", "dbus_address": "d"}
        self._write("pool-dd", **{k: v for k, v in pooled.items() if k != "name"})
        fake_pool = mock.Mock()
        fake_pool.acquire.return_value = pooled
        with mock.patch.object(wm, "hydrate_desktop_env"), mock.patch.object(wm, "_POOL", fake_pool), mock.patch.object(
            wm, "hypr_json", return_value=[]
        ), mock.patch.object(hypr_ipc, "eval_lua"), mock.patch.object(wm, "_boot_sandbox") as cold, mock.patch.object(wm, "request_telemetry_publish"):
            out = wm.create_sandbox("agent9", width=1280, height=800)
        cold.assert_not_called()
        self.assertTrue(out["from_pool"])
        self.assertEqual(out["name"], "agent9")

    def test_show_cursor_requests_bypass_the_pool(self) -> None:
        fake_pool = mock.Mock()
        with mock.patch.object(wm, "hydrate_desktop_env"), mock.patch.object(wm, "_POOL", fake_pool), mock.patch.object(
            wm, "_boot_sandbox", return_value={"name": "c1", "timings_ms": {}}
        ) as cold, mock.patch.object(wm, "request_telemetry_publish"):
            wm.create_sandbox("c1", show_cursor=True)
        fake_pool.acquire.assert_not_called()
        cold.assert_called_once()


class _FakeHypr:
    """A Unix-socket server speaking just enough of Hyprland's request protocol."""

    def __init__(self, path: str, replies: dict[str, str]):
        self.path = path
        self.replies = replies
        self.seen: list[str] = []
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.srv.bind(path)
        self.srv.listen(8)
        self.stop = False
        self.t = threading.Thread(target=self._loop, daemon=True)
        self.t.start()

    def _loop(self) -> None:
        self.srv.settimeout(0.1)
        while not self.stop:
            try:
                conn, _ = self.srv.accept()
            except (socket.timeout, OSError):
                continue
            with conn:
                cmd = conn.recv(65536).decode()
                self.seen.append(cmd)
                conn.sendall(self.replies.get(cmd, "unknown request").encode())

    def close(self) -> None:
        self.stop = True
        self.t.join(1)
        self.srv.close()


class TestHyprIpc(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory(dir="/tmp")
        self.path = str(Path(self.td.name) / "s.sock")

    def tearDown(self) -> None:
        self.td.cleanup()

    def test_json_query_dispatch_and_error_paths(self) -> None:
        srv = _FakeHypr(
            self.path,
            {
                "j/clients": json.dumps([{"address": "0x1", "pid": 7}]),
                'dispatch hl.dsp.exec_cmd("exec x")': "ok",
                "dispatch bad": "error: nope",
                "version": "Hyprland 0.57",
            },
        )
        try:
            self.assertEqual(hypr_ipc.request_json(self.path, "clients")[0]["pid"], 7)
            self.assertEqual(hypr_ipc.dispatch(self.path, 'hl.dsp.exec_cmd("exec x")'), "ok")
            with self.assertRaises(hypr_ipc.HyprIPCError):
                hypr_ipc.dispatch(self.path, "bad")
            self.assertTrue(hypr_ipc.wait_ready(self.path, 1.0))
        finally:
            srv.close()

    def test_unreachable_socket_raises_ipc_error_and_hypr_json_falls_back(self) -> None:
        with self.assertRaises(hypr_ipc.HyprIPCError):
            hypr_ipc.request(self.path, "j/clients", timeout=0.2)
        env = {"XDG_RUNTIME_DIR": self.td.name, "HYPRLAND_INSTANCE_SIGNATURE": "nosuch"}
        with mock.patch.object(wm, "_run_json", return_value=[{"fallback": True}]) as rj:
            self.assertEqual(wm.hypr_json(["clients"], env=env), [{"fallback": True}])
        rj.assert_called_once()

    def test_wait_ready_gives_up(self) -> None:
        self.assertFalse(hypr_ipc.wait_ready(self.path, 0.1))


class TestFileGate(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory()

    def tearDown(self) -> None:
        self.td.cleanup()

    def gate(self, slots: int) -> FileGate:
        return FileGate("t", slots, directory=Path(self.td.name), poll_sec=0.005)

    def test_bounded_slots_queue_then_release(self) -> None:
        g = self.gate(2)
        order: list[str] = []
        with g.slot(timeout=1):
            with g.slot(timeout=1):
                with self.assertRaises(GateTimeout):
                    with g.slot(timeout=0.05):
                        order.append("never")
                self.assertEqual(g.busy_slots(), 2)
        self.assertEqual(g.busy_slots(), 0)
        self.assertEqual(order, [])

    def test_waiter_gets_the_slot_when_a_holder_leaves(self) -> None:
        g = self.gate(1)
        got: list[int] = []

        def waiter() -> None:
            with g.slot(timeout=2) as queued_ms:
                got.append(queued_ms)

        with g.slot(timeout=1):
            t = threading.Thread(target=waiter)
            t.start()
            time.sleep(0.1)
            self.assertEqual(got, [])
        t.join(2)
        self.assertEqual(len(got), 1)
        self.assertGreaterEqual(got[0], 50)

    def test_slot_is_released_when_the_block_raises(self) -> None:
        g = self.gate(1)
        with self.assertRaises(ValueError):
            with g.slot(timeout=1):
                raise ValueError("boom")
        with g.slot(timeout=0.2):
            pass

    def test_no_wait_mode_refuses_immediately(self) -> None:
        g = self.gate(1)
        with g.slot(timeout=1):
            t0 = time.monotonic()
            with self.assertRaises(GateTimeout):
                with g.slot(timeout=0.0, wait=False):
                    pass
            self.assertLess(time.monotonic() - t0, 0.2)


class TestLoadScale(unittest.TestCase):
    def test_scale_is_one_with_headroom_and_capped_when_oversubscribed(self) -> None:
        self.assertEqual(scale_for_ratio(0.0), 1.0)
        self.assertEqual(scale_for_ratio(0.75), 1.0)
        self.assertAlmostEqual(scale_for_ratio(1.25), 2.0)
        self.assertEqual(scale_for_ratio(50.0), MAX_SCALE)


class TestCpuSampler(unittest.TestCase):
    def test_busy_fraction_comes_from_proc_stat_deltas_not_the_lagging_load_average(self) -> None:
        from engine import load

        reads = iter([(1000, 900), (1100, 910), (1300, 1010)])  # (total, idle) jiffies
        s = load.CpuSampler(min_window_sec=0.0)
        with mock.patch.object(load.CpuSampler, "_read", staticmethod(lambda: next(reads))):
            s.busy()  # primes the sample
            self.assertAlmostEqual(s.busy(), 0.9)  # 100 jiffies, 10 idle
            self.assertAlmostEqual(s.busy(), 0.5)  # 200 jiffies, 100 idle

    def test_load_scale_ignores_a_stale_load_average_when_the_cpu_is_idle_now(self) -> None:
        from engine import load

        sampler = mock.Mock()
        sampler.busy.return_value = 0.1
        with mock.patch.object(load, "_SAMPLER", sampler), mock.patch.object(load, "load_ratio", return_value=3.0), mock.patch.object(
            load, "_CACHE", (0.0, 1.0)
        ):
            self.assertEqual(load.load_scale(), 1.0)
        sampler.busy.return_value = 0.95
        with mock.patch.object(load, "_SAMPLER", sampler), mock.patch.object(load, "load_ratio", return_value=3.0), mock.patch.object(
            load, "_CACHE", (0.0, 1.0)
        ):
            self.assertGreater(load.load_scale(), 1.5)


class TestLoadAwareBudgets(unittest.TestCase):
    def test_ax_and_screenshot_budgets_scale_with_machine_load(self) -> None:
        from engine import load

        with mock.patch.object(load, "load_scale", return_value=1.0):
            self.assertEqual(load.scaled_ms(120, cap_ms=1000), 120)
        with mock.patch.object(load, "load_scale", return_value=3.0):
            self.assertEqual(load.scaled_ms(120, cap_ms=1000), 360)
            self.assertEqual(load.scaled_ms(400, cap_ms=1000), 1000)  # capped


class TestLaunchReturnsWindowIdAndReadiness(unittest.TestCase):
    def test_tier1_launch_returns_window_id_from_the_driver_lookup(self) -> None:
        clients = [
            [{"address": "0xold", "pid": 1, "workspace": {"name": "cua-s1"}}],
            [
                {"address": "0xold", "pid": 1, "workspace": {"name": "cua-s1"}},
                {"address": "0xnew", "pid": 4242, "workspace": {"name": "cua-s1"}, "class": "app", "title": "T"},
            ],
        ]
        looked: list[tuple[int, str | None, str]] = []

        def lookup(pid: int, sandbox: str | None, backend: str) -> int | None:
            looked.append((pid, sandbox, backend))
            return 99 if len(looked) >= 2 else None  # the driver sees the window a poll later

        with mock.patch.object(wm, "hydrate_desktop_env"), mock.patch.object(wm, "resolve_desktop_command", return_value="app"), mock.patch.object(
            wm, "hypr_json", side_effect=lambda *a, **k: clients.pop(0) if len(clients) > 1 else clients[0]
        ), mock.patch.object(wm, "hypr_dispatch"), mock.patch.object(wm, "request_telemetry_publish"):
            res = wm.launch_isolated_app("app", slot="s1", window_lookup=lookup)
        self.assertTrue(res["ok"])
        self.assertEqual(res["window_id"], 99)
        self.assertEqual(res["pid"], 4242)
        self.assertEqual(looked[0], (4242, None, "wayland"))

    def test_sandbox_launch_reports_focus_readiness_and_uses_x11_only_for_xwayland(self) -> None:
        meta = {"name": "sb1", "runtime_dir": "/tmp/none", "wayland_display": "w", "hypr_sig": "s", "dbus_address": "d", "wl_socket": "/x"}
        new = {"address": "0xnew", "pid": 77, "xwayland": False, "class": "q", "title": "t"}
        seq = [[], [new]]
        with mock.patch.object(wm, "hydrate_desktop_env"), mock.patch.object(wm, "resolve_desktop_command", return_value="app"), mock.patch.object(
            wm, "load_sandbox", return_value=meta
        ), mock.patch.object(wm, "hypr_json", side_effect=lambda *a, **k: seq.pop(0) if len(seq) > 1 else seq[0]), mock.patch.object(
            wm, "hypr_dispatch"
        ), mock.patch.object(wm, "_wait_client_focused", return_value=True) as focus, mock.patch.object(
            wm, "ensure_x11_daemon"
        ) as x11, mock.patch.object(wm, "request_telemetry_publish"):
            res = wm.launch_isolated_app("app", sandbox="sb1", window_lookup=lambda p, s, b: 5)
        self.assertTrue(res["focused"])
        self.assertEqual(res["window_id"], 5)
        self.assertEqual(res["recommended_backend"], "wayland")
        focus.assert_called_once()
        x11.assert_not_called()  # the X11 daemon is lazy: a Wayland app never starts it

    def test_x11_daemon_is_not_part_of_sandbox_boot(self) -> None:
        import inspect

        src = inspect.getsource(wm._boot_sandbox_unlocked)
        self.assertNotIn("cua-x11", src)
        self.assertIn("cua-x11", inspect.getsource(wm.ensure_x11_daemon))


class TestTypedTextVerification(unittest.TestCase):
    def _engine(self) -> SystemOneEngine:
        return SystemOneEngine(mock.Mock())

    def test_visible_when_text_in_a_field_value_or_ocr_line_even_with_an_ocr_misread(self) -> None:
        e = self._engine()
        self.assertTrue(e._typed_text_visible({"candidates": [{"label": "Tag", "value": "qt-sandbox-ok"}], "status_lines": []}, "qt-sandbox-ok"))
        self.assertTrue(e._typed_text_visible({"candidates": [{"label": "QT SANDBOX OK"}], "status_lines": []}, "qt-sandbox-ok"))
        self.assertTrue(e._typed_text_visible({"candidates": [{"label": "qt-sandbox-0k"}], "status_lines": []}, "qt-sandbox-ok"))
        self.assertFalse(e._typed_text_visible({"candidates": [{"label": "Release Tag"}, {"label": "Apply Export"}], "status_lines": []}, "qt-sandbox-ok"))
        self.assertIsNone(e._typed_text_visible({"candidates": [], "status_lines": []}, "qt-sandbox-ok"))

    def test_dropped_keystrokes_are_retyped_once_by_clearing_first(self) -> None:
        e = self._engine()
        empty = {"candidates": [{"label": "Release Tag"}], "status_lines": [], "fingerprint": "a"}
        landed = {"candidates": [{"label": "Release Tag", "value": "v1.2.3"}], "status_lines": [], "fingerprint": "b"}
        item = {"text_to_type": "v1.2.3", "cand": {"label": "Release Tag", "role": "text", "value": ""}}
        retries: list[dict[str, Any]] = []
        with mock.patch.object(e, "_observe", side_effect=[empty, landed]), mock.patch.object(
            e, "_execute_action", side_effect=lambda *a, **k: (retries.append(a[4]), {"ok": True})[1]
        ), mock.patch("engine.cua_loop.time.sleep"):
            out, n = e._verify_typed_text(lambda *a, **k: {}, {}, empty, empty, item, goal="g", extra_text="", use_ocr="auto", timer=None)
        self.assertEqual(n, 1)
        self.assertIs(out, landed)
        self.assertTrue(retries[0]["value"])  # truthy value selects the select-all + clear + type route

    def test_text_that_landed_is_never_retyped_and_costs_no_extra_read(self) -> None:
        e = self._engine()
        landed = {"candidates": [{"label": "Release Tag", "value": "v1.2.3"}], "status_lines": []}
        item = {"text_to_type": "v1.2.3", "cand": {"label": "Release Tag", "role": "text"}}
        with mock.patch.object(e, "_observe") as obs, mock.patch.object(e, "_execute_action") as act:
            out, n = e._verify_typed_text(lambda *a, **k: {}, {}, landed, landed, item, goal="g", extra_text="", use_ocr="auto", timer=None)
        self.assertEqual(n, 0)
        obs.assert_not_called()
        act.assert_not_called()

    def test_password_fields_are_never_read_back_or_retyped(self) -> None:
        e = self._engine()
        item = {"text_to_type": "hunter2", "cand": {"label": "Password", "role": "password text"}}
        with mock.patch.object(e, "_observe") as obs, mock.patch.object(e, "_execute_action") as act:
            out, n = e._verify_typed_text(lambda *a, **k: {}, {}, {}, {"candidates": [{"label": "x"}], "status_lines": []}, item, goal="g", extra_text="", use_ocr="auto", timer=None)
        self.assertEqual(n, 0)
        obs.assert_not_called()
        act.assert_not_called()


class TestTypedTextGatesTheSubmit(unittest.TestCase):
    """The driver reads a set_value field back; a batch must not submit a form whose text did not land."""

    def _items(self) -> list[dict[str, Any]]:
        field = {"label": "Output Name", "role": "text", "source": "ax", "element_token": "s1:4"}
        button = {"label": "Run Export", "role": "push button", "source": "ax", "element_token": "s1:5"}
        return [
            {"action_kind": "type_into_candidate", "cand": field, "text_to_type": "omega-v2", "step_rec": {}},
            {"action_kind": "click_candidate", "cand": button, "text_to_type": None, "step_rec": {}},
        ]

    def _run(self, readbacks: list[str]) -> tuple[list[dict[str, Any]], list[list[str]]]:
        e = SystemOneEngine(mock.Mock())
        calls: list[list[str]] = []
        replies = iter(readbacks)

        def exec_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
            tools = [st["tool"] for st in args.get("steps", [])]
            calls.append(tools)
            steps = []
            for st in args.get("steps", []):
                msg = "Clicked element [5]."
                if st["tool"] == "set_value":
                    msg = f"Set value of element [4] to 'omega-v2' (path=ax); read back '{next(replies)}'."
                steps.append({"index": len(steps), "ok": True, "message": msg, "tool": st["tool"]})
            return {"structuredContent": {"ok": True, "executed": len(steps), "failed_step": None, "steps": steps, "total": len(steps)}}

        out = e._execute_desktop_batch(exec_tool, {"pid": 1, "window_id": 2, "sandbox": "s"}, {"mode": "window"}, self._items())
        return out, calls

    def test_typing_runs_first_and_a_matching_read_back_lets_the_click_follow(self) -> None:
        out, calls = self._run(["omega-v2"])
        self.assertEqual(calls, [["set_value"], ["click"]])
        self.assertTrue(all(r["ok"] for r in out))
        self.assertEqual(len(out), 2)

    def test_one_bad_read_back_is_retyped_before_the_click(self) -> None:
        out, calls = self._run(["", "omega-v2"])
        self.assertEqual(calls, [["set_value"], ["set_value"], ["click"]])
        self.assertTrue(all(r["ok"] for r in out))

    def test_text_that_never_reads_back_stops_before_the_submit_click(self) -> None:
        out, calls = self._run(["", ""])
        self.assertEqual(calls, [["set_value"], ["set_value"]])  # the click was never sent
        self.assertEqual(len(out), 1)
        self.assertFalse(out[0]["ok"])
        self.assertTrue(out[0]["known_state"])

    def test_readback_parser_treats_a_missing_read_back_as_unknown_not_a_mismatch(self) -> None:
        f = SystemOneEngine._readback_mismatch
        self.assertFalse(f("Set value of element [4] to 'x'.", "x"))
        self.assertFalse(f("... read back 'x'.", "x"))
        self.assertTrue(f("... read back ''.", "x"))
        self.assertFalse(f("... read back 'it's'.", "it's"))

    def test_keystroke_typing_with_no_settle_observation_still_gets_verified(self) -> None:
        e = SystemOneEngine(mock.Mock())
        empty = {"candidates": [{"label": "Output Name", "value": ""}], "status_lines": []}
        landed = {"candidates": [{"label": "Output Name", "value": "omega-v2"}], "status_lines": []}
        item = {"text_to_type": "omega-v2", "cand": {"label": "Output Name", "role": "text"}}
        with mock.patch.object(e, "_observe", side_effect=[empty, empty, landed]) as obs, mock.patch.object(
            e, "_execute_action", return_value={"ok": True}
        ) as act, mock.patch("engine.cua_loop.time.sleep"):
            out, n = e._verify_typed_text(lambda *a, **k: {}, {}, empty, None, item, goal="g", extra_text="", use_ocr="auto", timer=None)
        self.assertEqual(n, 1)
        self.assertIs(out, landed)
        self.assertEqual(obs.call_count, 3)
        act.assert_called_once()


class TestBridgeWiring(unittest.TestCase):
    def test_cleanup_destroys_the_pool(self) -> None:
        from engine import mcp_bridge

        srv = mcp_bridge.BridgeServer.__new__(mcp_bridge.BridgeServer)
        srv._cleaned = False
        srv.owned_main_sessions = set()
        srv.main_child = mock.Mock()
        srv.sandbox_children = {}
        srv.router = mock.Mock()
        with mock.patch.object(mcp_bridge, "stop_pool") as stopper, mock.patch.object(mcp_bridge, "publish_telemetry_snapshot"):
            srv.cleanup()
        stopper.assert_called_once()

    def test_x11_daemon_starts_only_when_the_x11_backend_is_requested(self) -> None:
        from engine import mcp_bridge

        srv = mcp_bridge.BridgeServer.__new__(mcp_bridge.BridgeServer)
        srv.sandbox_children = {}
        srv.client_init_params = None
        meta = {"name": "sb", "wl_socket": "/w", "x11_socket": "/x", "runtime_dir": "/r", "wayland_display": "w", "hypr_sig": "s", "dbus_address": "d"}
        with mock.patch.object(mcp_bridge, "load_sandbox", return_value=meta), mock.patch.object(
            mcp_bridge, "ensure_x11_daemon", return_value=meta
        ) as x11:
            srv._get_sandbox_child("sb", "wayland")
            x11.assert_not_called()
            srv._get_sandbox_child("sb", "x11")
            x11.assert_called_once_with("sb")

    def test_act_slots_queue_tier1_for_a_seat_but_not_sandbox_agents(self) -> None:
        from engine import mcp_bridge

        td = tempfile.TemporaryDirectory()
        try:
            srv = mcp_bridge.BridgeServer.__new__(mcp_bridge.BridgeServer)
            srv._act_gate = FileGate("a", 8, directory=Path(td.name))
            srv._seat_gate = FileGate("s", 1, directory=Path(td.name), poll_sec=0.005)
            srv._queue_timeout = 0.1
            with srv._act_slots({}):  # tier-1 agent holds the only seat
                with srv._act_slots({"sandbox": "q"}):  # a sandbox agent is not seat-limited
                    pass
                with self.assertRaises(GateTimeout):
                    with srv._act_slots({}):
                        pass
        finally:
            td.cleanup()


class TestReviewFindingsPoolAndBoot(unittest.TestCase):
    """Regression tests for the review's pool / boot / IPC / gate findings (R2-*, R1-F6)."""

    # R2-pool-stopall-inflight-boot
    def test_boot_in_flight_during_stop_all_is_discarded_not_added_to_the_pool(self) -> None:
        clock, fake = FakeClock(), FakeSandboxes()
        stopped = {"at": 0.0}
        wall = {"t": 100.0}
        holder: dict[str, Any] = {}

        def boot_then_stop_all() -> dict[str, Any]:
            meta = fake.boot()
            stopped["at"] = 150.0  # `stop-all` ran while this sandbox was still booting
            return meta

        pool = make_pool(fake, clock, boot_fn=boot_then_stop_all, wall_clock=lambda: wall["t"], revoked_fn=lambda armed: stopped["at"] > armed)
        holder["pool"] = pool
        pool.arm()
        clock.advance(2)
        pool.tick()
        self.assertEqual(pool.snapshot()["ready"], 0)
        self.assertEqual(fake.live(), [], "the late-finishing boot must be destroyed")

    def test_revoked_tick_drains_ready_entries(self) -> None:
        clock, fake = FakeClock(), FakeSandboxes()
        stopped = {"at": 0.0}
        pool = make_pool(fake, clock, wall_clock=lambda: 100.0, revoked_fn=lambda armed: stopped["at"] > armed)
        pool.arm()
        clock.advance(2)
        pool.tick()
        self.assertEqual(pool.snapshot()["ready"], 1)
        stopped["at"] = 150.0
        self.assertEqual(pool.tick(), "revoked")
        self.assertEqual(pool.snapshot()["ready"], 0)
        self.assertEqual(fake.live(), [])

    # R2-meta-written-late-leak
    def test_boot_writes_a_provisional_meta_before_launching_anything(self) -> None:
        td = tempfile.TemporaryDirectory()
        state = Path(td.name) / "sb"
        rt_root = Path(td.name) / "rt"
        seen: dict[str, Any] = {}

        def fake_dispatch(code: str, env: Any = None) -> None:
            seen["metas_at_launch"] = [json.loads(p.read_text()) for p in state.glob("*.json")]
            raise RuntimeError("stop here")

        parent = Path(td.name) / "wl"
        parent.write_text("")
        try:
            with mock.patch.object(wm, "SANDBOX_STATE_DIR", state), mock.patch.object(wm, "SB_RT_ROOT", rt_root), mock.patch.object(
                wm, "_ensure_private_rt_root", lambda: rt_root.mkdir(parents=True, exist_ok=True)
            ), mock.patch.object(wm, "hypr_dispatch", fake_dispatch), mock.patch.dict(
                os.environ, {"XDG_RUNTIME_DIR": td.name, "WAYLAND_DISPLAY": "wl"}
            ):
                with self.assertRaises(RuntimeError):
                    wm._boot_sandbox_unlocked("x1", width=800, height=600, show_cursor=False, pooled=True)
        finally:
            td.cleanup()
        (meta,) = seen["metas_at_launch"]
        self.assertTrue(meta["booting"])
        self.assertEqual(meta["owner_pid"], os.getpid())
        self.assertTrue(meta["pooled"])
        self.assertTrue(str(meta["runtime_dir"]).startswith(str(rt_root)))

    def test_in_flight_boot_meta_is_not_pruned_but_a_dead_owner_one_is(self) -> None:
        td = tempfile.TemporaryDirectory()
        state = Path(td.name)
        cleaned: list[str] = []
        try:
            (state / "live.json").write_text(json.dumps({"name": "live", "booting": True, "owner_pid": os.getpid(), "created_at": time.time(), "pooled": True}))
            (state / "dead.json").write_text(json.dumps({"name": "dead", "booting": True, "owner_pid": 2**22 + 777, "created_at": time.time(), "pooled": True}))
            with mock.patch.object(wm, "SANDBOX_STATE_DIR", state), mock.patch.object(
                wm, "cleanup_sandbox_meta", lambda m, f=None: (cleaned.append(m["name"]), f.unlink() if f else None)
            ):
                self.assertEqual(wm.list_sandboxes(), [])  # not usable yet, but not pruned either
                self.assertEqual([m["name"] for m in wm.list_sandboxes(include_booting=True)], ["live"])
                self.assertEqual(wm.count_pooled(), 1)  # counts against the global cap
        finally:
            td.cleanup()
        self.assertEqual(cleaned, ["dead"])

    def test_cleanup_of_a_provisional_meta_kills_the_recorded_process_group(self) -> None:
        td = tempfile.TemporaryDirectory()
        try:
            rt_root = Path(td.name) / "rt"
            rt = rt_root / "ab12"
            rt.mkdir(parents=True)
            (rt / "hypr.pgid").write_text("424242")
            killed: list[Any] = []
            with mock.patch.object(wm, "SB_RT_ROOT", rt_root), mock.patch.object(wm, "_kill_targets", lambda t: killed.extend(t)):
                wm.cleanup_sandbox_meta({"name": "p", "runtime_dir": str(rt), "booting": True})
        finally:
            td.cleanup()
        self.assertIn(("pgid", 424242), killed)

    # R2-adopt-vs-foreign-stopall
    def test_adoption_of_a_sandbox_killed_meanwhile_falls_back_to_cold_boot(self) -> None:
        td = tempfile.TemporaryDirectory()
        state = Path(td.name)
        meta = {"name": "pool-zz", "pooled": True, "owner_pid": os.getpid(), "width": 1280, "height": 800, "runtime_dir": "/x", "hypr_sig": "s", "wayland_display": "w", "dbus_address": "d"}
        (state / "pool-zz.json").write_text(json.dumps(meta))
        cleaned: list[str] = []
        try:
            with mock.patch.object(wm, "SANDBOX_STATE_DIR", state), mock.patch.object(wm, "_sandbox_alive", lambda m: False), mock.patch.object(
                wm, "hypr_json", return_value=[]
            ), mock.patch.object(hypr_ipc, "eval_lua"), mock.patch.object(
                wm, "cleanup_sandbox_meta", lambda m, f=None: (cleaned.append(m["name"]), f.unlink() if f else None)
            ):
                self.assertIsNone(wm._adopt_pooled(meta, "mine", 1280, 800))
            self.assertFalse((state / "mine.json").exists())
        finally:
            td.cleanup()
        self.assertEqual(cleaned, ["mine"])

    # R2-dispatch-double-exec
    def test_dispatch_is_not_replayed_through_hyprctl_after_it_was_sent(self) -> None:
        err = hypr_ipc.HyprIPCError("timed out")
        err.sent = True
        env = {"XDG_RUNTIME_DIR": "/x", "HYPRLAND_INSTANCE_SIGNATURE": "sig"}
        with mock.patch.object(hypr_ipc, "dispatch", side_effect=err), mock.patch.object(wm.subprocess, "check_call") as cc:
            with self.assertRaises(hypr_ipc.HyprIPCError):
                wm.hypr_dispatch("hl.dsp.exec_cmd('x')", env=env)
        cc.assert_not_called()

    def test_dispatch_falls_back_to_hyprctl_only_when_nothing_was_sent(self) -> None:
        err = hypr_ipc.HyprIPCError("connect refused")  # sent stays False
        env = {"XDG_RUNTIME_DIR": "/x", "HYPRLAND_INSTANCE_SIGNATURE": "sig"}
        with mock.patch.object(hypr_ipc, "dispatch", side_effect=err), mock.patch.object(wm.subprocess, "check_call") as cc:
            wm.hypr_dispatch("hl.dsp.exec_cmd('x')", env=env)
        cc.assert_called_once()

    def test_ipc_request_marks_sent_after_a_reply_timeout(self) -> None:
        td = tempfile.TemporaryDirectory(dir="/tmp")
        path = str(Path(td.name) / "s.sock")
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(path)
        srv.listen(1)
        try:
            with self.assertRaises(hypr_ipc.HyprIPCError) as cm:
                hypr_ipc.request(path, "dispatch x", timeout=0.2)  # connection accepted by the kernel, never answered
            self.assertTrue(cm.exception.sent)
            with self.assertRaises(hypr_ipc.HyprIPCError) as cm2:
                hypr_ipc.request(str(Path(td.name) / "nope.sock"), "dispatch x", timeout=0.2)
            self.assertFalse(cm2.exception.sent)
        finally:
            srv.close()
            td.cleanup()

    # R2-gate-probe-steals-slot
    def test_busy_slots_probe_never_blocks_a_concurrent_acquire(self) -> None:
        td = tempfile.TemporaryDirectory()
        try:
            gate = FileGate("probe", 1, Path(td.name))
            stop = threading.Event()
            polls = {"n": 0}

            def poll() -> None:
                while not stop.is_set():
                    gate.busy_slots()
                    polls["n"] += 1

            t = threading.Thread(target=poll, daemon=True)
            t.start()
            try:
                misses = 0
                for _ in range(300):
                    fd = gate.try_acquire()
                    if fd is None:
                        misses += 1
                    else:
                        os.close(fd)
                self.assertEqual(misses, 0, "a free slot was refused while status was polling")
            finally:
                stop.set()
                t.join(2)
            self.assertGreater(polls["n"], 0)
            with gate.slot():
                self.assertEqual(gate.busy_slots(), 1)
            self.assertEqual(gate.busy_slots(), 0)
        finally:
            td.cleanup()

    # R1-F6
    def test_retry_guard_only_replays_input_tools_on_an_explicit_pre_execution_rejection(self) -> None:
        from engine.mcp_bridge import _should_retry_contention as retry

        def res(text: str, **sc: Any) -> dict[str, Any]:
            return {"isError": True, "content": [{"type": "text", "text": text}], "structuredContent": sc}

        self.assertFalse(retry("run_steps", res("Server busy while typing", failed_step=1)))  # no `executed`
        self.assertFalse(retry("run_steps", res("lane busy", executed=2)))
        self.assertTrue(retry("run_steps", res("lane busy", executed=0)))
        self.assertFalse(retry("type_text", res("Server busy: label 'reserved'")))
        self.assertTrue(retry("click", res("no", code="lane_busy")))
        self.assertTrue(retry("get_window_state", res("lease capacity")))


if __name__ == "__main__":
    unittest.main()
