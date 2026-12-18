#!/usr/bin/env python3
"""
Real screenshot-per-step vision-model baseline for omarchy-agent-cua.

Measures an actual screenshot + vision-model decision + action loop on the
same Chrome 6-step local test form and GTK4 4-step flow used in
`tests/e2e_benchmark.py`, using a locally available Ollama vision model
(e.g. `llava:latest`) without fabricating estimates.

Requires a running Ollama server with the target vision model already pulled.
Never downloads models or touches the user's active desktop/focus.
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import statistics
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any

from PIL import Image

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from engine.perception import extract_png_from_mcp_result, parse_ax_elements, parse_browser_refs
from tests.e2e_benchmark import (
    GTK4_STUDIO_APP,
    LocalFormServer,
    McpClient,
    hypr_snapshot,
)


def _downscale_png_b64(png_bytes: bytes, max_dim: int = 1024) -> tuple[str, int, int]:
    im = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    w, h = im.size
    if max(w, h) > max_dim:
        scale = max_dim / float(max(w, h))
        im = im.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.BILINEAR)
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=85)
    return base64.b64encode(buf.getvalue()).decode("ascii"), w, h


def ollama_vision_step(
    base_url: str,
    model: str,
    png_bytes: bytes,
    prompt: str,
    action_choices: list[str],
    candidate_choices: list[str],
    *,
    timeout_sec: float = 120.0,
    num_gpu: int = -1,
) -> tuple[dict[str, Any], int]:
    img_b64, _w, _h = _downscale_png_b64(png_bytes)
    schema = {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": action_choices},
            "candidate": {"type": "string", "enum": candidate_choices},
            "text": {"type": "string"},
        },
        "required": ["action", "candidate", "text"],
        "additionalProperties": False,
    }
    options: dict[str, Any] = {"temperature": 0, "num_predict": 96}
    if num_gpu >= 0:
        options["num_gpu"] = num_gpu
    payload = {
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are a GUI automation agent. Look at the screenshot and choose the single next "
                    "action toward the goal. Return ONLY valid JSON matching the schema."
                ),
            },
            {"role": "user", "content": prompt, "images": [img_b64]},
        ],
        "stream": False,
        "format": schema,
        "keep_alive": "10m",
        "options": options,
    }
    t0 = time.perf_counter()
    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/api/chat",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    dt_ms = round((time.perf_counter() - t0) * 1000)
    content = ((data.get("message") or {}).get("content")) or "{}"
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError:
        parsed = {"action": "done", "candidate": "NONE", "text": "", "raw": content[:120]}
    return parsed, dt_ms


def run_chrome_vision_baseline(
    base_url: str,
    model: str,
    sb_name: str,
    *,
    max_steps: int = 8,
    timeout_sec: float = 120.0,
    num_gpu: int = -1,
) -> dict[str, Any]:
    cli = McpClient()
    goal = (
        'Click "Create Issue", type "Fix frame-clock repaint" into "Issue Title", '
        'type "devops-bot" into "Assignee", select "Critical" in "Severity", '
        'check "Notify on-call channel", and click "Submit Issue".'
    )
    with LocalFormServer() as srv:
        try:
            br_res = cli.call("cua_launch_browser", {"sandbox": sb_name, "url": srv.url})
            br = br_res.get("structuredContent") or {}
            if br_res.get("isError") or not br.get("ok"):
                return {"ok": False, "error": f"cua_launch_browser failed: {br}"}
            tid, tab_id = br["target_id"], br["tab_id"]
            time.sleep(0.25)

            t_loop = time.perf_counter()
            history: list[str] = []
            step_traces: list[dict[str, Any]] = []
            turn_ms_list: list[int] = []
            shot_ms_list: list[int] = []

            for step in range(1, max_steps + 1):
                ts0 = time.perf_counter()
                bs = cli.call(
                    "get_browser_state",
                    {
                        "sandbox": sb_name,
                        "target_id": tid,
                        "tab_id": tab_id,
                        "snapshot_format": "semantic_v2",
                        "include_screenshot": True,
                    },
                )
                shot_ms = round((time.perf_counter() - ts0) * 1000)
                shot_ms_list.append(shot_ms)
                png = extract_png_from_mcp_result(bs)
                if not png:
                    return {"ok": False, "error": "No screenshot returned from get_browser_state"}
                cands, status_lines = parse_browser_refs(bs.get("structuredContent") or {})
                cands = cands[:24]
                cand_lines = [f"[{i}] {c['role']} | label={c['label']!r} | value={c['value']!r}" for i, c in enumerate(cands)]
                cand_choices = [str(i) for i in range(len(cands))] + ["NONE"]

                prompt = (
                    f"Goal: {goal}\n"
                    f"Completed steps: {history or ['none']}\n"
                    f"Visible controls:\n" + "\n".join(cand_lines) + "\n"
                    'Pick action ("click", "type", "select", or "done"), candidate index (or "NONE"), '
                    'and text (empty string if clicking/done).'
                )
                decision, v_ms = ollama_vision_step(
                    base_url,
                    model,
                    png,
                    prompt,
                    ["click", "type", "select", "done"],
                    cand_choices,
                    timeout_sec=timeout_sec,
                    num_gpu=num_gpu,
                )
                turn_ms_list.append(v_ms)
                act = str(decision.get("action") or "done")
                cidx = str(decision.get("candidate") or "NONE")
                txt = str(decision.get("text") or "")

                rec: dict[str, Any] = {
                    "step": step,
                    "shot_ms": shot_ms,
                    "vision_ms": v_ms,
                    "action": act,
                    "candidate": cidx,
                    "text": txt,
                }
                if act == "done" or not cidx.isdigit() or int(cidx) >= len(cands):
                    step_traces.append(rec)
                    break

                chosen = cands[int(cidx)]
                ref = chosen["ref"]
                if act == "click":
                    ex = cli.call(
                        "browser_click",
                        {"sandbox": sb_name, "target_id": tid, "tab_id": tab_id, "ref": ref, "input_route": "dom_event"},
                    )
                elif act == "select" or chosen["role"] in ("combobox", "combo box", "select"):
                    ex = cli.call(
                        "browser_select",
                        {"sandbox": sb_name, "target_id": tid, "tab_id": tab_id, "ref": ref, "label": txt},
                    )
                else:
                    ex = cli.call(
                        "browser_type",
                        {"sandbox": sb_name, "target_id": tid, "tab_id": tab_id, "ref": ref, "text": txt, "replace": True},
                    )
                rec["exec_ok"] = not bool(ex.get("isError"))
                rec["target_label"] = chosen["label"]
                step_traces.append(rec)
                history.append(f"{act} {chosen['label']!r} {txt!r}".strip())
                time.sleep(0.05)

            loop_ms = round((time.perf_counter() - t_loop) * 1000)
            time.sleep(0.1)
            sub = srv.last_submission()
            gt_ok = (
                sub is not None
                and sub.get("title") == "Fix frame-clock repaint"
                and sub.get("owner") == "devops-bot"
                and sub.get("sev") == "Critical"
                and sub.get("notify") is True
            )
            return {
                "scenario": "chrome",
                "model": model,
                "ok": gt_ok,
                "ground_truth_submission": sub,
                "steps_executed": len(step_traces),
                "loop_wall_ms": loop_ms,
                "total_vision_ms": sum(turn_ms_list),
                "median_turn_vision_ms": round(statistics.median(turn_ms_list), 1) if turn_ms_list else 0,
                "total_shot_ms": sum(shot_ms_list),
                "trace": step_traces,
            }
        except Exception as exc:
            return {"scenario": "chrome", "model": model, "ok": False, "error": str(exc)[:220]}
        finally:
            try:
                cli.call("cua_sandbox_destroy", {"name": sb_name})
            except Exception:
                pass
            cli.close()


def run_gtk4_vision_baseline(
    base_url: str,
    model: str,
    slot: str,
    script_path: str,
    td: Path,
    *,
    max_steps: int = 6,
    timeout_sec: float = 120.0,
    num_gpu: int = -1,
) -> dict[str, Any]:
    res_file = td / f"vbase_gtk4_{slot}_{time.time_ns()}.txt"
    cli = McpClient()
    goal = 'Switch to "Export" tab, check "Include Metadata", type "omega-v2" into output field, and click "Run Export".'
    try:
        launched = cli.call("cua_launch_app", {"app": f"python3 {script_path} {res_file}", "slot": slot})["structuredContent"]
        if not launched.get("ok"):
            return {"scenario": "gtk4", "model": model, "ok": False, "error": f"launch failed: {launched}"}
        pid, wid = launched["pid"], launched["window_id"]
        t_loop = time.perf_counter()
        history: list[str] = []
        step_traces: list[dict[str, Any]] = []
        turn_ms_list: list[int] = []
        shot_ms_list: list[int] = []

        for step in range(1, max_steps + 1):
            ts0 = time.perf_counter()
            ws = cli.call(
                "get_window_state",
                {"pid": pid, "window_id": wid, "tree_format": "elements", "include_screenshot": True, "max_elements": 120},
            )
            shot_ms = round((time.perf_counter() - ts0) * 1000)
            shot_ms_list.append(shot_ms)
            png = extract_png_from_mcp_result(ws)
            if not png:
                return {"scenario": "gtk4", "model": model, "ok": False, "error": "No screenshot from get_window_state"}
            cands, _ = parse_ax_elements(ws.get("structuredContent") or {})
            cands = cands[:20]
            cand_lines = [f"[{i}] {c['role']} | label={c['label']!r} | value={c['value']!r}" for i, c in enumerate(cands)]
            cand_choices = [str(i) for i in range(len(cands))] + ["NONE"]

            prompt = (
                f"Goal: {goal}\n"
                f"Completed steps: {history or ['none']}\n"
                f"Visible controls:\n" + "\n".join(cand_lines) + "\n"
                'Pick action ("click", "type", or "done"), candidate index (or "NONE"), and text.'
            )
            decision, v_ms = ollama_vision_step(
                base_url,
                model,
                png,
                prompt,
                ["click", "type", "done"],
                cand_choices,
                timeout_sec=timeout_sec,
                num_gpu=num_gpu,
            )
            turn_ms_list.append(v_ms)
            act = str(decision.get("action") or "done")
            cidx = str(decision.get("candidate") or "NONE")
            txt = str(decision.get("text") or "")
            rec: dict[str, Any] = {
                "step": step,
                "shot_ms": shot_ms,
                "vision_ms": v_ms,
                "action": act,
                "candidate": cidx,
                "text": txt,
            }
            if act == "done" or not cidx.isdigit() or int(cidx) >= len(cands):
                step_traces.append(rec)
                break

            chosen = cands[int(cidx)]
            if act == "type" and chosen.get("element_token"):
                ex = cli.call("set_value", {"pid": pid, "element_token": chosen["element_token"], "value": txt})
            elif chosen.get("element_token"):
                ex = cli.call("click", {"pid": pid, "window_id": wid, "element_token": chosen["element_token"]})
            else:
                ex = {"isError": True}
            rec["exec_ok"] = not bool(ex.get("isError"))
            rec["target_label"] = chosen["label"]
            step_traces.append(rec)
            history.append(f"{act} {chosen['label']!r} {txt!r}".strip())
            time.sleep(0.08)

        loop_ms = round((time.perf_counter() - t_loop) * 1000)
        gt_txt = res_file.read_text(encoding="utf-8").strip() if res_file.exists() else ""
        gt_ok = gt_txt == "Status: Exported omega-v2 (with-meta)"
        return {
            "scenario": "gtk4",
            "model": model,
            "ok": gt_ok,
            "ground_truth_text": gt_txt,
            "steps_executed": len(step_traces),
            "loop_wall_ms": loop_ms,
            "total_vision_ms": sum(turn_ms_list),
            "median_turn_vision_ms": round(statistics.median(turn_ms_list), 1) if turn_ms_list else 0,
            "total_shot_ms": sum(shot_ms_list),
            "trace": step_traces,
        }
    except Exception as exc:
        return {"scenario": "gtk4", "model": model, "ok": False, "error": str(exc)[:220]}
    finally:
        try:
            cli.call("cua_close_workspace", {"slot": slot})
        except Exception:
            pass
        cli.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="Measure a real screenshot-per-step vision baseline via local Ollama.")
    ap.add_argument("--base-url", default="http://127.0.0.1:11434")
    ap.add_argument("--model", default="llava:latest")
    ap.add_argument("--reps", type=int, default=1)
    ap.add_argument("--timeout", type=float, default=120.0)
    ap.add_argument("--num-gpu", type=int, default=-1)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    # Warm up model once so cold load is recorded separately
    im = Image.new("RGB", (320, 200), (20, 24, 30))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    print(f"[vision-baseline] Warming up {args.model} at {args.base_url}...", flush=True)
    _, warm_ms = ollama_vision_step(
        args.base_url,
        args.model,
        buf.getvalue(),
        "Reply done.",
        ["done"],
        ["NONE"],
        timeout_sec=args.timeout,
        num_gpu=args.num_gpu,
    )
    print(f"[vision-baseline] Warmup complete in {warm_ms} ms", flush=True)

    before = hypr_snapshot()
    report: dict[str, Any] = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "model": args.model,
        "base_url": args.base_url,
        "num_gpu": args.num_gpu,
        "warmup_ms": warm_ms,
        "reps": args.reps,
        "chrome_runs": [],
        "gtk4_runs": [],
    }
    with tempfile.TemporaryDirectory() as td_str:
        td = Path(td_str)
        gtk_p = str(td / "gtk_studio.py")
        Path(gtk_p).write_text(GTK4_STUDIO_APP, encoding="utf-8")
        for r in range(args.reps):
            print(f"[vision-baseline] chrome rep {r+1}/{args.reps}...", flush=True)
            res_c = run_chrome_vision_baseline(
                args.base_url, args.model, f"vbase-chr-{r}", timeout_sec=args.timeout, num_gpu=args.num_gpu
            )
            report["chrome_runs"].append(res_c)
            print(f"  -> chrome ok={res_c.get('ok')} steps={res_c.get('steps_executed')} wall_ms={res_c.get('loop_wall_ms')} med_turn_ms={res_c.get('median_turn_vision_ms')}", flush=True)

            print(f"[vision-baseline] gtk4 rep {r+1}/{args.reps}...", flush=True)
            res_g = run_gtk4_vision_baseline(
                args.base_url, args.model, f"vbase-gtk-{r}", gtk_p, td, timeout_sec=args.timeout, num_gpu=args.num_gpu
            )
            report["gtk4_runs"].append(res_g)
            print(f"  -> gtk4 ok={res_g.get('ok')} steps={res_g.get('steps_executed')} wall_ms={res_g.get('loop_wall_ms')} med_turn_ms={res_g.get('median_turn_vision_ms')}", flush=True)

    after = hypr_snapshot()
    report["focus_invariant"] = {
        "activewindow_unchanged": before["activewindow_address"] == after["activewindow_address"],
        "monitors_active_ws_unchanged": before["monitors_active_ws"] == after["monitors_active_ws"],
    }
    if args.out:
        p = Path(args.out)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(f"Saved vision baseline report to {p}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
