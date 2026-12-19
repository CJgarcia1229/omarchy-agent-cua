#!/usr/bin/env python3
"""
Live validation of the five assumptions the replay cache (engine/trace_memory.py) makes about the real driver.

  a. run_steps failure schema (failed step, phase, per-step ok) is what replay parses
  b. run_steps `observe` returns enough state for post-condition checks (full tree vs diff, status text)
  c. (covered by tests/memory_benchmark.py qt6: the sandbox Qt6 app is OCR-only, so it is refused at record time)
  d. main-desktop Tier-1 replay: background delivery only, never foreground / bring_to_front, no focus change
  e. browser replay acts only on the pinned target/tab (a same-origin decoy window must stay untouched)

All GUI work runs on hidden `name:cua-*` workspaces or nested sandboxes. Uses a temporary memory store.

  python3 tests/memory_validation.py [--out /tmp/validation.json]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
for p in (str(REPO_ROOT), str(HERE)):
    if p not in sys.path:
        sys.path.insert(0, p)

import e2e_benchmark as eb  # noqa: E402
import memory_benchmark as mb  # noqa: E402
from engine.cua_loop import SystemOneEngine  # noqa: E402
from engine.decision_models import DecisionRouter  # noqa: E402
from engine.mcp_bridge import BridgeServer  # noqa: E402
from engine.trace_memory import MemoryStore, MuscleMemoryController  # noqa: E402
from engine.workspace_mgr import CUA_BIN, MAIN_SOCKET  # noqa: E402

checks: list[dict[str, Any]] = []


def check(name: str, ok: bool, **detail: Any) -> bool:
    checks.append({"check": name, "ok": bool(ok), **detail})
    print(f"[val] {'PASS' if ok else 'FAIL'} {name} {json.dumps(detail, default=str)[:300] if detail else ''}", flush=True)
    return bool(ok)


def launch_form(cli: eb.McpClient, td: Path, slot: str, res: Path, app_src: str | None = None) -> dict[str, Any]:
    script = td / "validation_form.py"
    script.write_text(mb.stabilize_app_id(app_src or mb.GTK_FORM_APP), encoding="utf-8")
    l = cli.call("cua_launch_app", {"app": f"python3 {script} {res}", "slot": slot})["structuredContent"]
    assert l.get("ok") and l.get("pid") and l.get("window_id"), l
    return {"pid": l["pid"], "window_id": l["window_id"]}


# ---------------------------------------------------------------------------
# a + b: raw run_steps behaviour
# ---------------------------------------------------------------------------

def validate_run_steps_schema(td: Path) -> None:
    cli = eb.McpClient()
    res = td / "val_ab.txt"
    try:
        tgt = launch_form(cli, td, "val-ab", res)
        base = dict(tgt)
        obs = {"tree_format": "both", "include_screenshot": False, "max_elements": 250, "since": None}
        cli.call("get_window_state", {**base, "tree_format": "both", "include_screenshot": False})
        steps = [
            {"tool": "click", "args": {**base, "role": "tab", "name": "Details"}, "timeout_ms": 2500},
            {"tool": "set_value", "args": {**base, "role": "textbox", "name": "Project Name", "value": "v1"}, "timeout_ms": 2500},
            {"tool": "set_value", "args": {**base, "role": "textbox", "name": "Nope", "value": "x"}, "timeout_ms": 800},
            {"tool": "click", "args": {**base, "role": "button", "name": "Save Project"}},
        ]
        r = cli.call("run_steps", {**base, "steps": steps, "delivery_mode": "background", "foreground_fallback": False, "observe": obs})
        sc = r.get("structuredContent") or {}
        failed = next((s for s in sc.get("steps", []) if isinstance(s, dict) and s.get("index") == sc.get("failed_step")), {})
        check(
            "a1 find-failure schema",
            bool(r.get("isError"))
            and sc.get("ok") is False
            and sc.get("failed_step") == 2
            and sc.get("executed") == 3
            and sc.get("total") == 4
            and failed.get("ok") is False
            and failed.get("phase") == "find"
            and failed.get("code") == "not_found"
            and "message" in failed
            and all(s.get("ok") for s in sc["steps"] if s.get("index") != 2)
            and len(sc["steps"]) == 3,
            keys=sorted(sc.keys()),
            failed_keys=sorted(failed.keys()),
            phase=failed.get("phase"),
            code=failed.get("code"),
            n_step_entries=len(sc.get("steps", [])),
        )
        check("a2 failure carries a usable observation", isinstance(((sc.get("observation") or {}).get("state") or {}).get("elements"), list))

        r2 = cli.call(
            "run_steps",
            {
                **base,
                "steps": [{"tool": "set_value", "args": {**base, "role": "textbox", "name": "Project Name", "value": "abc"}, "timeout_ms": 2500, "expect": [{"role": "textbox", "name": "Project Name", "value": "zzz"}]}],
                "delivery_mode": "background",
                "foreground_fallback": False,
                "observe": obs,
            },
        )
        sc2 = r2.get("structuredContent") or {}
        f2 = (sc2.get("steps") or [{}])[0]
        check(
            "a3 expect-failure schema (action already ran)",
            sc2.get("ok") is False and sc2.get("failed_step") == 0 and f2.get("phase") == "expect" and f2.get("code") == "unexpected_state",
            phase=f2.get("phase"),
            code=f2.get("code"),
        )

        # b: full tree vs diff
        ok_steps = [{"tool": "set_value", "args": {**base, "role": "textbox", "name": "Owner", "value": "o1"}, "timeout_ms": 2500}]
        r_full = cli.call("run_steps", {**base, "steps": ok_steps, "delivery_mode": "background", "foreground_fallback": False, "observe": obs})
        st_full = ((r_full.get("structuredContent") or {}).get("observation") or {}).get("state") or {}
        names_full = {e.get("label") for e in st_full.get("elements", [])}
        diff_steps = [{"tool": "set_value", "args": {**base, "role": "textbox", "name": "Owner", "value": "o2"}, "timeout_ms": 2500}]
        r_diff = cli.call(
            "run_steps",
            {**base, "steps": diff_steps, "delivery_mode": "background", "foreground_fallback": False, "observe": {"tree_format": "elements", "include_screenshot": False, "max_elements": 250}},
        )
        st_diff = ((r_diff.get("structuredContent") or {}).get("observation") or {}).get("state") or {}
        names_diff = {e.get("label") for e in st_diff.get("elements", [])}
        check(
            "b1 observe with since:null returns the FULL tree",
            "Details" in names_full and "Project Name" in names_full and st_full.get("since_status") != "diff",
            n_elements=len(st_full.get("elements", [])),
            total=st_full.get("total_element_count"),
        )
        check(
            "b2 observe without since returns only a DIFF (what replay used to post-check)",
            st_diff.get("since_status") == "diff" and "Details" not in names_diff and len(names_diff) < len(names_full),
            since_status=st_diff.get("since_status"),
            n_elements=len(st_diff.get("elements", [])),
            total=st_diff.get("total_element_count"),
        )
        # click Save, the effect shows up in the markdown status line (not in `elements`)
        cli.call("run_steps", {**base, "steps": [{"tool": "click", "args": {**base, "role": "button", "name": "Save Project"}}], "delivery_mode": "background", "foreground_fallback": False})
        t0 = time.perf_counter()
        seen_ms = None
        file_ms = None
        while time.perf_counter() - t0 < 3:
            gs = cli.call("get_window_state", {**base, "tree_format": "both", "include_screenshot": False})["structuredContent"]
            if seen_ms is None and "Status: Saved" in str(gs.get("tree_markdown")):
                seen_ms = round((time.perf_counter() - t0) * 1000)
            if file_ms is None and res.exists():
                file_ms = round((time.perf_counter() - t0) * 1000)
            if seen_ms is not None and file_ms is not None:
                break
            time.sleep(0.02)
        gs_el = cli.call("get_window_state", {**base, "tree_format": "elements", "include_screenshot": False})["structuredContent"]
        check(
            "b3 status text exists only in the markdown rendering; effect lands after the click returned",
            seen_ms is not None and "Saved" not in json.dumps(gs_el.get("elements")),
            status_visible_after_ms=seen_ms,
            app_wrote_file_after_ms=file_ms,
        )
    finally:
        try:
            cli.call("cua_close_workspace", {"slot": "val-ab"})
        finally:
            cli.close()


# ---------------------------------------------------------------------------
# replay-level: mid-batch failure parse
# ---------------------------------------------------------------------------

def validate_replay_failure_parse(td: Path) -> None:
    store = MemoryStore(td / "val-fail" / "recipes.json")
    mc = MuscleMemoryController(store, default_mode="auto")
    eng = SystemOneEngine(DecisionRouter())
    sc = mb.SCENARIOS["gtk_form"]

    def one(i: int, variant: Any, mode: str) -> dict[str, Any]:
        cli = eb.McpClient()
        res = td / f"val_fail_{i}.txt"
        try:
            src = sc["variant2_app"](sc["app"]) if variant == "v2" else sc["app"]
            tgt = launch_form(cli, td, f"val-f{i}", res, src)
            v = mb.mk_values(i)
            calls: list[tuple[str, dict]] = []

            def ex(n: str, a: dict[str, Any]) -> dict[str, Any]:
                calls.append((n, a))
                return cli.call(n, a)

            params = {**tgt, "decider": "hybrid", "goal": sc["goal"](v), "text_inputs": sc["text_inputs"](v), "max_steps": 8, "return_final_screenshot": False, "memory": mode}
            s, _ = mc.execute_cua_act(ex, eng.act, params)
            return {"summary": s, "calls": calls, "file": res.read_text() if res.exists() else ""}
        finally:
            try:
                cli.call("cua_close_workspace", {"slot": f"val-f{i}"})
            finally:
                cli.close()

    rec = one(0, None, "auto")
    check("replay-parse 0 recorded", rec["summary"]["memory"]["recorded"] is True, skip=rec["summary"]["memory"]["record_skip_reason"])
    bad = one(1, "v2", "auto")
    m = bad["summary"]["memory"]
    first_rs = next((a for n, a in bad["calls"] if n == "run_steps"), {})
    # the batch ran tab + Project Name, failed on the missing Owner field: 2 logical steps were already executed
    check(
        "replay-parse 1 mid-batch find failure -> exactly the executed steps are counted, residual goal starts after them",
        m["hit"] and m["fallback"] and m["steps_replayed"] == 2 and m["fallback_reason"].startswith("step_2:find"),
        steps_replayed=m["steps_replayed"],
        reason=m["fallback_reason"],
        status=bad["summary"]["status"],
    )
    first_actions = [(n, a.get("steps")) for n, a in bad["calls"] if n == "run_steps"]
    n_batches = len(first_actions)
    check("replay-parse 2 the batch was not re-sent step by step (no repeated action)", n_batches == 1 or all("Details" not in json.dumps(x[1]) for x in first_actions[1:]), n_run_steps_calls=n_batches)
    check("replay-parse 3 no wrong write: nothing saved on the impossible variant", bad["file"] == "" and bad["summary"]["status"] != "completed", file=bad["file"][:40])
    check("replay-parse 4 batch request used full-tree observe", (first_rs.get("observe") or {}).get("since", "missing") is None, observe=first_rs.get("observe"))


# ---------------------------------------------------------------------------
# d: main-desktop replay keeps background delivery and never takes focus (through the real bridge routing)
# ---------------------------------------------------------------------------

class LoggingChild:
    """Wraps the real driver connection and records every request that actually reaches cua-driver."""

    def __init__(self, inner: Any):
        self.inner = inner
        self.requests: list[tuple[str, dict[str, Any]]] = []

    def request(self, method: str, params: dict[str, Any], **kw: Any) -> Any:
        if method == "tools/call":
            self.requests.append((params.get("name"), json.loads(json.dumps(params.get("arguments") or {}))))
        return self.inner.request(method, params, **kw)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)


def _flatten_steps(args: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    out = []
    for item in args.get("steps") or []:
        if isinstance(item, dict) and "tool" in item:
            out.append((item["tool"], item.get("args") or {}))
    return out


def validate_main_desktop_focus(td: Path) -> None:
    from engine.mcp_bridge import McpChild

    env = os.environ.copy()
    env["CUA_DRIVER_RS_ENABLE_WAYLAND"] = "1"
    env["CUA_DRIVER_FAST_PATH"] = "on"
    child = LoggingChild(McpChild(str(MAIN_SOCKET), env))
    srv = BridgeServer.__new__(BridgeServer)
    srv.default_session = "agent-val"
    srv.default_cursor = "cursor-val"
    srv.default_slot = "s-val"
    srv.extra_alias_prefix = ""
    srv._alias_to_canonical = {}
    srv.owned_main_sessions = set()
    srv.tool_props = {}
    srv.cached_tools = None
    srv.client_init_params = None
    srv.main_child = child  # type: ignore[assignment]
    srv.sandbox_children = {}
    srv.router = DecisionRouter()
    srv.engine = SystemOneEngine(srv.router)
    srv.memory_store = MemoryStore(td / "val-d" / "recipes.json")
    srv.memory = MuscleMemoryController(srv.memory_store, default_mode="off")
    srv._cleaned = True

    sc = mb.SCENARIOS["gtk_form"]
    cli = eb.McpClient()
    before = eb.hypr_snapshot()
    sampler = mb.HyprSampler(period=0.05)
    try:
        for i, mode in ((0, "auto"), (1, "auto"), (2, "auto")):
            res = td / f"val_d_{i}.txt"
            tgt = launch_form(cli, td, f"val-d{i}", res)
            v = mb.mk_values(i)
            params = {**tgt, "decider": "hybrid", "goal": sc["goal"](v), "text_inputs": sc["text_inputs"](v), "max_steps": 8, "return_final_screenshot": False, "memory": mode}
            n0 = len(child.requests)
            if i == 1:
                sampler.__enter__()
            out = srv._handle_tool_call("cua_act", params)["structuredContent"]
            if i == 1:
                sampler.__exit__()
            reqs = child.requests[n0:]
            if i == 0:
                check("d0 recorded on the main desktop", out["memory"]["recorded"] is True, skip=out["memory"]["record_skip_reason"])
                continue
            if i == 2:
                # a second replay, only used to broaden the delivery audit
                pass
            tools = [n for n, _ in reqs]
            flat: list[tuple[str, dict[str, Any]]] = []
            for n, a in reqs:
                flat.append((n, a))
                if n == "run_steps":
                    flat.extend(_flatten_steps(a))
            input_tools = {"click", "type_text", "press_key", "hotkey", "scroll", "set_value", "right_click", "double_click", "drag"}
            fg = [n for n, a in flat if a.get("delivery_mode") == "foreground"]
            fallback_true = [n for n, a in flat if a.get("foreground_fallback") is True]
            forbidden = [n for n in tools if n in ("bring_to_front", "set_window_frame", "invoke_menu", "launch_app", "kill_app", "move_cursor")]
            top_level_input_modes = {a.get("delivery_mode") for n, a in reqs if n in input_tools | {"run_steps"}}
            if i == 1:
                check("d1 replay hit with zero decider calls", out["memory_hit"] and not out["memory"]["fallback"] and out["total_decider_ms"] == 0, status=out["status"])
            check(
                f"d{i}x main-desktop requests: background only, no foreground_fallback, no focus-taking tool",
                not fg and not fallback_true and not forbidden and top_level_input_modes <= {"background"},
                tools=sorted(set(tools)),
                top_level_delivery=sorted(str(x) for x in top_level_input_modes),
            )
            gt = json.loads(res.read_text()) if res.exists() else None
            check(f"d{i}y ground truth correct", gt == {"project": v["name"], "owner": v["owner"]}, gt=gt)
        rep = sampler.report()
        after = eb.hypr_snapshot()
        check(
            "d-focus hyprctl sampling during replay: no hidden workspace visible/active, active window and workspaces unchanged",
            not rep["hidden_workspace_became_visible_or_active"]
            and before["activewindow_address"] == after["activewindow_address"]
            and before["monitors_active_ws"] == after["monitors_active_ws"],
            samples=rep["samples"],
            active_windows_seen=rep["distinct_active_windows_seen"],
            cursor_positions_seen=rep["distinct_cursor_positions_seen"],
        )
    finally:
        for i in range(3):
            try:
                cli.call("cua_close_workspace", {"slot": f"val-d{i}"})
            except Exception:
                pass
        cli.close()
        try:
            child.inner.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# e: browser replay acts only on the pinned target/tab
# ---------------------------------------------------------------------------

def validate_browser_pinning(td: Path) -> None:
    store = MemoryStore(td / "val-e" / "recipes.json")
    mc = MuscleMemoryController(store, default_mode="auto")
    eng = SystemOneEngine(DecisionRouter())
    sc = mb.SCENARIOS["chrome"]

    def page_state(cli: eb.McpClient, sb: str, tid: str, tab: str) -> dict[str, Any]:
        st = cli.call("get_browser_state", {"sandbox": sb, "target_id": tid, "tab_id": tab, "snapshot_format": "semantic_v2", "include_screenshot": False}).get("structuredContent") or {}
        names = {str(r.get("name")) for r in st.get("refs", [])}
        values = {str(r.get("name")): r.get("value") for r in st.get("refs", []) if r.get("value")}
        return {"names": names, "values": values, "text": json.dumps(st)}

    for order in ("target_first", "target_second"):
        cli = eb.McpClient()
        srv = mb.PresetFormServer(False)
        srv.__enter__()
        sb = f"val-e-{order[:8]}"
        try:
            launches = []
            for _ in range(2):
                br = cli.call("cua_launch_browser", {"sandbox": sb, "url": srv.url}).get("structuredContent") or {}
                assert br.get("ok"), br
                launches.append(br)
            tgt, decoy = (launches[0], launches[1]) if order == "target_first" else (launches[1], launches[0])
            time.sleep(0.6)

            def run(mode: str, v: dict[str, str]) -> dict[str, Any]:
                params = {"sandbox": sb, "target_id": tgt["target_id"], "tab_id": tgt["tab_id"], "decider": "hybrid", "goal": sc["goal"](v), "text_inputs": sc["text_inputs"](v), "max_steps": 10, "return_final_screenshot": False, "memory": mode}
                calls: list[tuple[str, dict[str, Any]]] = []

                def ex(n: str, a: dict[str, Any]) -> dict[str, Any]:
                    calls.append((n, a))
                    return cli.call(n, a)

                s, _ = mc.execute_cua_act(ex, eng.act, params)
                return {"summary": s, "calls": calls}

            # record on the target window, then reload both windows to a clean state and replay
            r1 = run("auto", mb.mk_chrome_values(0))
            if order == "target_first":
                check("e0 recorded on the pinned target", r1["summary"]["memory"]["recorded"] is True, skip=r1["summary"]["memory"]["record_skip_reason"])
            for br in (tgt, decoy):
                cli.call("browser_navigate", {"sandbox": sb, "target_id": br["target_id"], "tab_id": br["tab_id"], "url": srv.url})
            time.sleep(0.5)
            srv.clear_submissions()
            r2 = run("auto", mb.mk_chrome_values(1))
            m = r2["summary"]["memory"]
            used = {(a.get("target_id"), a.get("tab_id")) for n, a in r2["calls"] if n.startswith("browser_") or n == "get_browser_state"}
            check(
                f"e1[{order}] replay hit, every browser call pinned to the target (target_id, tab_id)",
                m["hit"] and not m["fallback"] and used == {(tgt["target_id"], tgt["tab_id"])},
                pinned_pairs=len(used),
            )
            dec = page_state(cli, sb, decoy["target_id"], decoy["tab_id"])
            tg = page_state(cli, sb, tgt["target_id"], tgt["tab_id"])
            v1 = mb.mk_chrome_values(1)
            check(
                f"e2[{order}] decoy window untouched, target window shows the result",
                (v1["name"] + " repaint") not in dec["text"] and "Created #421" not in dec["text"] and "Created #421" in tg["text"],
                decoy_has_banner="Created #421" in dec["text"],
                target_has_banner="Created #421" in tg["text"],
            )
            for _ in range(40):  # the page shows the banner before its POST reaches the server
                if srv.submissions:
                    break
                time.sleep(0.05)
            sub = srv.last_submission()
            check(
                f"e3[{order}] exactly one submission with the new values",
                len(srv.submissions) == 1 and sub is not None and sub.get("title") == v1["name"] + " repaint" and sub.get("owner") == v1["owner"],
                n_submissions=len(srv.submissions),
            )
            bad_tools = [n for n, _ in r2["calls"] if n in ("press_key", "hotkey", "click", "type_text", "browser_navigate", "bring_to_front")]
            check(f"e4[{order}] no unpinnable desktop-level input during browser replay", not bad_tools, tools=bad_tools)
        finally:
            try:
                cli.call("cua_sandbox_destroy", {"name": sb})
            finally:
                srv.__exit__()
                cli.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    td = Path(tempfile.mkdtemp(prefix="mem-val-", dir=os.environ.get("TMPDIR") or "/tmp"))
    os.chmod(td, 0o700)
    try:
        for fn in (validate_run_steps_schema, validate_replay_failure_parse, validate_main_desktop_focus, validate_browser_pinning):
            try:
                fn(td)
            except Exception as exc:  # noqa: BLE001
                check(f"{fn.__name__} completed", False, error=f"{type(exc).__name__}: {exc}"[:300])
    finally:
        import shutil

        shutil.rmtree(td, ignore_errors=True)
    out = {"timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "checks": checks, "all_ok": all(c["ok"] for c in checks)}
    if args.out:
        Path(args.out).write_text(json.dumps(out, indent=2, default=str) + "\n", encoding="utf-8")
    print(f"validation: {sum(c['ok'] for c in checks)}/{len(checks)} checks passed")
    return 0 if out["all_ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
