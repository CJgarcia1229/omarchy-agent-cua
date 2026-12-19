#!/usr/bin/env python3
"""
Independent blind System-1 decider benchmark runner.

Loads test cases from `tests/cases_blind.json`, validates their schema, and
evaluates the requested decider backends without modifying `tests/decider_benchmark.py`.
Supports `--engine-root <dir>` so a committed snapshot (e.g. from `git archive HEAD engine`)
can be benchmarked independently of working-tree edits.
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CASES_PATH = REPO_ROOT / "tests" / "cases_blind.json"

CANDIDATE_LINE_RE = re.compile(r"^\[(\d+)\]\s+")
PENDING_KV_RE = re.compile(r'([A-Za-z0-9_]+)="([^"]*)"')


def validate_cases(cases: list[dict[str, Any]]) -> list[str]:
    """Schema-check every blind test case and verify targets exist in candidates."""
    errors: list[str] = []
    seen_ids: set[str] = set()

    for idx, case in enumerate(cases):
        prefix = f"case[{idx}] ({case.get('id', '?')})"
        for req in ("id", "category", "label", "rationale", "state", "questions", "expected"):
            if req not in case or not case[req]:
                errors.append(f"{prefix}: missing or empty required field '{req}'")
        cid = case.get("id")
        if isinstance(cid, str):
            if cid in seen_ids:
                errors.append(f"{prefix}: duplicate case id '{cid}'")
            seen_ids.add(cid)

        state = case.get("state", "")
        questions = case.get("questions", {})
        expected = case.get("expected", {})
        alternates = case.get("alternates", [])

        # Parse candidate indices from state
        cand_indices: set[str] = set()
        pending_keys: set[str] = set()
        in_candidates = False
        for line in state.splitlines():
            if line.startswith("Pending Text Inputs:"):
                for m in PENDING_KV_RE.finditer(line):
                    pending_keys.add(m.group(1))
            elif line.strip() == "Candidates:":
                in_candidates = True
                continue
            elif in_candidates:
                m = CANDIDATE_LINE_RE.match(line.strip())
                if m:
                    cand_indices.add(m.group(1))

        if not cand_indices:
            errors.append(f"{prefix}: no candidates parsed from state")

        # Validate questions structure
        if not isinstance(questions, dict) or not questions:
            errors.append(f"{prefix}: questions must be a non-empty object")
            continue

        for qk, qdef in questions.items():
            qtype = qdef.get("type")
            if qtype not in ("Choice", "Noul"):
                errors.append(f"{prefix}: question '{qk}' has unsupported type '{qtype}'")
            if qtype == "Choice":
                choices = qdef.get("choices")
                if not isinstance(choices, list) or not choices:
                    errors.append(f"{prefix}: Choice question '{qk}' missing choices")
                elif qk in ("candidate", "match"):
                    for ch in choices:
                        if ch != "NONE" and ch not in cand_indices:
                            errors.append(f"{prefix}: choice '{ch}' in '{qk}' not in state candidates {sorted(cand_indices)}")
                    for ci in cand_indices:
                        if ci not in choices:
                            errors.append(f"{prefix}: state candidate '{ci}' missing from '{qk}' choices")

        # Validate expected and alternates
        all_acceptable = [expected] + (alternates if isinstance(alternates, list) else [])
        for alt_i, exp in enumerate(all_acceptable):
            tag = "expected" if alt_i == 0 else f"alternates[{alt_i - 1}]"
            if not isinstance(exp, dict) or not exp:
                errors.append(f"{prefix}: {tag} must be a non-empty object")
                continue
            if set(exp.keys()) != set(expected.keys()):
                errors.append(f"{prefix}: {tag} keys {sorted(exp.keys())} != expected keys {sorted(expected.keys())}")
            for k, v in exp.items():
                if k not in questions:
                    errors.append(f"{prefix}: {tag} key '{k}' not in questions")
                    continue
                qdef = questions[k]
                if qdef.get("type") == "Choice":
                    if v not in qdef.get("choices", []):
                        errors.append(f"{prefix}: {tag}.{k}='{v}' not in choices {qdef.get('choices')}")
                    if k in ("candidate", "match") and v != "NONE" and v not in cand_indices:
                        errors.append(f"{prefix}: {tag}.{k}='{v}' not found in state candidates")
                    if k == "text_key" and pending_keys and v not in pending_keys:
                        errors.append(f"{prefix}: {tag}.text_key='{v}' not in Pending Text Inputs {sorted(pending_keys)}")
                elif qdef.get("type") == "Noul":
                    if not isinstance(v, bool):
                        errors.append(f"{prefix}: {tag}.{k} must be bool for Noul question")

            # Sanity check: click/type must target a real candidate (not NONE)
            ak = exp.get("action_kind")
            cand = exp.get("candidate")
            if ak in ("click_candidate", "type_into_candidate") and cand == "NONE":
                errors.append(f"{prefix}: {tag} has action_kind='{ak}' with candidate='NONE'")
            if ak in ("done", "press_return", "scroll_down", "scroll_up", "need_system2_vision") and cand is not None and cand != "NONE":
                errors.append(f"{prefix}: {tag} has action_kind='{ak}' with non-NONE candidate='{cand}'")

    return errors


def _matches_expected(got: dict[str, Any], case: dict[str, Any]) -> bool:
    acceptable = [case["expected"]] + list(case.get("alternates") or [])
    for exp in acceptable:
        if all(got.get(k) == exp_v for k, exp_v in exp.items()):
            return True
    return False


def _run_blind_suite_for_backend(
    router: Any,
    backend_name: str,
    cases: list[dict[str, Any]],
    reps: int,
    percentile_fn: Any,
    base_runner: Any,
) -> dict[str, Any]:
    # Delegate directly to tests.decider_benchmark.run_suite_for_backend when no alternates exist.
    if not any(c.get("alternates") for c in cases):
        return base_runner(router, backend_name, cases, reps)

    if backend_name != "hybrid":
        backend = router.backends.get(backend_name)
        if not backend:
            return {"skipped": True, "reason": "unknown backend"}
        avail, reason = backend.is_available()
        if not avail:
            return {"skipped": True, "reason": reason}

    rep_accuracies: list[float] = []
    rep_passed_counts: list[int] = []
    all_case_latencies_ms: list[float] = []
    total_bypass_hits = 0
    total_calls = 0
    total_errors = 0
    model_used = ""
    per_case_summary: dict[str, dict[str, Any]] = {}

    for _ in range(reps):
        rep_passed = 0
        for case in cases:
            cid = case["id"]
            rec = per_case_summary.setdefault(
                cid,
                {
                    "id": cid,
                    "category": case.get("category", "uncategorized"),
                    "label": case["label"],
                    "passed_reps": 0,
                    "total_reps": 0,
                    "bypass_reps": 0,
                    "latencies_ms": [],
                    "last_got": None,
                    "expected": case["expected"],
                    "alternates": case.get("alternates") or [],
                    "last_backend": None,
                    "errors": [],
                },
            )
            rec["total_reps"] += 1
            total_calls += 1
            t0 = time.perf_counter()
            try:
                res = router.evaluate(
                    case["state"],
                    case["questions"],
                    backend_override=backend_name,
                    use_cache=False,
                )
                dt_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                all_case_latencies_ms.append(dt_ms)
                rec["latencies_ms"].append(dt_ms)
                model_used = str(res.get("model") or model_used)
                if res.get("bypassed"):
                    total_bypass_hits += 1
                    rec["bypass_reps"] += 1
                got = {k: (res["results"].get(k) or {}).get("answer") for k in case["expected"]}
                rec["last_got"] = got
                rec["last_backend"] = res.get("backend")
                if _matches_expected(got, case):
                    rep_passed += 1
                    rec["passed_reps"] += 1
            except Exception as exc:
                total_errors += 1
                rec["errors"].append(str(exc)[:160])

        rep_passed_counts.append(rep_passed)
        rep_accuracies.append(round((rep_passed / len(cases)) * 100.0, 2))

    sorted_lats = sorted(all_case_latencies_ms)
    by_cat: dict[str, dict[str, Any]] = {}
    for rec in per_case_summary.values():
        cat = rec["category"]
        entry = by_cat.setdefault(
            cat,
            {"passed_calls": 0, "total_calls": 0, "cases": 0, "cases_majority_pass": 0},
        )
        entry["passed_calls"] += rec["passed_reps"]
        entry["total_calls"] += rec["total_reps"]
        entry["cases"] += 1
        if rec["passed_reps"] * 2 >= rec["total_reps"]:
            entry["cases_majority_pass"] += 1
    for entry in by_cat.values():
        entry["accuracy_pct"] = round(
            (entry["passed_calls"] / max(entry["total_calls"], 1)) * 100.0, 1
        )

    case_list: list[dict[str, Any]] = []
    failed_cases: list[dict[str, Any]] = []
    for rec in per_case_summary.values():
        lats = rec["latencies_ms"]
        item = {
            "id": rec["id"],
            "category": rec["category"],
            "label": rec["label"],
            "passed_reps": rec["passed_reps"],
            "total_reps": rec["total_reps"],
            "bypass_reps": rec["bypass_reps"],
            "median_ms": round(statistics.median(lats), 2) if lats else None,
            "last_backend": rec["last_backend"],
            "expected": rec["expected"],
            "last_got": rec["last_got"],
            "errors": rec["errors"][:2],
        }
        if rec["alternates"]:
            item["alternates"] = rec["alternates"]
        case_list.append(item)
        if rec["passed_reps"] < rec["total_reps"]:
            failed_cases.append(
                {
                    "id": rec["id"],
                    "category": rec["category"],
                    "passed_reps": rec["passed_reps"],
                    "total_reps": rec["total_reps"],
                    "expected": rec["expected"],
                    "actual": rec["last_got"],
                    "last_backend": rec["last_backend"],
                }
            )

    return {
        "skipped": False,
        "backend": backend_name,
        "model": model_used,
        "cases": len(cases),
        "reps": reps,
        "passed_per_rep": rep_passed_counts,
        "median_passed": int(statistics.median(rep_passed_counts)) if rep_passed_counts else 0,
        "min_passed": min(rep_passed_counts) if rep_passed_counts else 0,
        "max_passed": max(rep_passed_counts) if rep_passed_counts else 0,
        "median_accuracy_pct": round(statistics.median(rep_accuracies), 1) if rep_accuracies else 0.0,
        "min_accuracy_pct": round(min(rep_accuracies), 1) if rep_accuracies else 0.0,
        "max_accuracy_pct": round(max(rep_accuracies), 1) if rep_accuracies else 0.0,
        "avg_latency_ms": round(statistics.mean(all_case_latencies_ms), 2) if all_case_latencies_ms else 0.0,
        "median_latency_ms": round(statistics.median(all_case_latencies_ms), 2) if all_case_latencies_ms else 0.0,
        "min_latency_ms": round(min(all_case_latencies_ms), 2) if all_case_latencies_ms else 0.0,
        "max_latency_ms": round(max(all_case_latencies_ms), 2) if all_case_latencies_ms else 0.0,
        "p95_latency_ms": round(percentile_fn(sorted_lats, 0.95), 2) if sorted_lats else 0.0,
        "bypass_hits": total_bypass_hits,
        "total_calls": total_calls,
        "bypass_rate_pct": round((total_bypass_hits / max(total_calls, 1)) * 100.0, 1),
        "errors": total_errors,
        "by_category": by_cat,
        "failed_cases": failed_cases,
        "case_details": case_list,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Run independent blind System-1 decider test cases.")
    ap.add_argument("--cases", default=str(DEFAULT_CASES_PATH), help="Path to blind cases JSON file.")
    ap.add_argument("--reps", type=int, default=1, help="Full suite repetitions per backend (default 1).")
    ap.add_argument(
        "--backends",
        default="local-heuristic,hybrid,typesafe-jev",
        help="Comma-separated backends to evaluate.",
    )
    ap.add_argument(
        "--engine-root",
        default=None,
        help="Optional directory containing an exported `engine/` package (e.g. from `git archive HEAD engine`).",
    )
    ap.add_argument("--out", default=None, help="Optional JSON output path.")
    ap.add_argument("--validate-only", action="store_true", help="Only validate the cases JSON and exit.")
    args = ap.parse_args()

    cases_path = Path(args.cases).resolve()
    cases = json.loads(cases_path.read_text(encoding="utf-8"))
    val_errors = validate_cases(cases)
    if val_errors:
        print(f"VALIDATION FAILED ({len(val_errors)} error(s)):", file=sys.stderr)
        for err in val_errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    cat_counts: dict[str, int] = {}
    for c in cases:
        cat_counts[c["category"]] = cat_counts.get(c["category"], 0) + 1
    print(f"Validated {len(cases)} blind cases across {len(cat_counts)} categories: {cat_counts}", flush=True)
    if args.validate_only:
        return 0

    # Ensure `--engine-root` takes precedence BEFORE importing engine or tests.decider_benchmark.
    if args.engine_root:
        engine_root = Path(args.engine_root).resolve()
        if not (engine_root / "engine").is_dir():
            print(f"ERROR: --engine-root '{engine_root}' does not contain an 'engine/' directory", file=sys.stderr)
            return 2
        sys.path.insert(0, str(engine_root))
    if str(REPO_ROOT) not in sys.path:
        sys.path.append(str(REPO_ROOT))

    import engine.config as engine_config  # noqa: E402
    import engine.decision_models as engine_dm  # noqa: E402
    from tests import decider_benchmark  # noqa: E402

    if args.engine_root:
        loaded_dm = Path(engine_dm.__file__).resolve()
        if not loaded_dm.is_relative_to(Path(args.engine_root).resolve()):
            print(f"ERROR: expected engine from --engine-root, got {loaded_dm}", file=sys.stderr)
            return 2

    cfg = engine_config.load_config()
    targets = [b.strip() for b in args.backends.split(",") if b.strip()]

    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "blind_bench_config.json"
        engine_config.save_config(cfg, cfg_path)
        router = engine_dm.DecisionRouter(config_path=cfg_path)

        report: dict[str, Any] = {
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "reps": args.reps,
            "cases_count": len(cases),
            "category_counts": cat_counts,
            "engine_source": "engine-root" if args.engine_root else "workspace",
            "results": {},
        }

        for bname in targets:
            print(f"[blind-bench] {bname}: {len(cases)} cases x {args.reps} rep(s)...", flush=True)
            report["results"][bname] = _run_blind_suite_for_backend(
                router,
                bname,
                cases,
                args.reps,
                decider_benchmark._percentile,
                decider_benchmark.run_suite_for_backend,
            )

    if args.out:
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(f"Saved report to {out_p}", flush=True)

    print("\n=== BLIND SUITE SUMMARY ===", flush=True)
    for bname, res in report["results"].items():
        if res.get("skipped"):
            print(f"  {bname:16s}: SKIPPED ({res.get('reason')})", flush=True)
            continue
        print(
            f"\nBackend: {bname} ({res['model']}) | "
            f"overall={res['median_passed']}/{res['cases']} ({res['median_accuracy_pct']}%) | "
            f"latency med={res['median_latency_ms']}ms max={res['max_latency_ms']}ms | "
            f"bypass={res['bypass_hits']}/{res['total_calls']} ({res['bypass_rate_pct']}%) | "
            f"err={res['errors']}",
            flush=True,
        )
        print("  Per-category accuracy:", flush=True)
        for cat, stats in sorted(res["by_category"].items()):
            acc = round((stats["passed_calls"] / max(stats["total_calls"], 1)) * 100.0, 1)
            print(
                f"    - {cat:20s}: {stats['passed_calls']}/{stats['total_calls']} ({acc}%)",
                flush=True,
            )
        failed = res.get("failed_cases") or []
        print(f"  Failed cases ({len(failed)}):", flush=True)
        for fc in failed:
            print(
                f"    - {fc['id']} [{fc['category']}]: expected={fc['expected']} actual={fc['actual']}",
                flush=True,
            )

    return 0


if __name__ == "__main__":
    sys.exit(main())
