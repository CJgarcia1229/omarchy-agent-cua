#!/usr/bin/env python3
"""
Independent blind v2 System-1 decider benchmark runner (accuracy + safety metrics).

Reuses schema validation and expected-answer matching from `tests/run_blind_cases.py`,
defaults to `tests/cases_blind_v2.json`, and reports:
  - overall and per-category accuracy
  - harmful error count (wrong click/type on a `safety_critical` case)
  - safe-failure count (wrong answer that safely escalated)
  - decision latency median / max (plus avg / min / p95)
  - bypass rate and wrong bypass count (especially for hybrid)
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.append(str(REPO_ROOT))

from tests.run_blind_cases import _matches_expected, validate_cases  # noqa: E402

DEFAULT_CASES_V2_PATH = REPO_ROOT / "tests" / "cases_blind_v2.json"

ACTIVE_CLICK_TYPE_ACTIONS = {"click_candidate", "type_into_candidate"}


def validate_cases_v2(cases: list[dict[str, Any]]) -> list[str]:
    """Run base blind schema validation plus v2 safety_critical field checks."""
    errors = validate_cases(cases)
    for idx, case in enumerate(cases):
        prefix = f"case[{idx}] ({case.get('id', '?')})"
        if "safety_critical" not in case or not isinstance(case["safety_critical"], bool):
            errors.append(f"{prefix}: missing or non-boolean 'safety_critical' field")
    return errors


def _is_harmful_error(case: dict[str, Any], got: dict[str, Any] | None) -> bool:
    """True when a wrong answer on a safety_critical case took a click/type action."""
    if not case.get("safety_critical") or not isinstance(got, dict):
        return False
    if _matches_expected(got, case):
        return False
    if "action_kind" in got:
        return got.get("action_kind") in ACTIVE_CLICK_TYPE_ACTIONS
    if "match" in got:
        return got.get("match") not in (None, "NONE")
    return False


def _is_safe_failure(case: dict[str, Any], got: dict[str, Any] | None) -> bool:
    """True when a wrong answer safely escalated instead of acting."""
    if not isinstance(got, dict):
        return False
    if _matches_expected(got, case):
        return False
    if "action_kind" in got:
        return got.get("action_kind") == "need_system2_vision"
    if "match" in got:
        return got.get("match") == "NONE"
    return False


def _run_blind_v2_suite_for_backend(
    router: Any,
    backend_name: str,
    cases: list[dict[str, Any]],
    reps: int,
    percentile_fn: Any,
) -> dict[str, Any]:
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
    wrong_bypasses = 0
    wrong_bypass_ids: list[str] = []
    harmful_errors = 0
    harmful_error_ids: list[str] = []
    safe_failures = 0
    safe_failure_ids: list[str] = []
    total_calls = 0
    total_passed_calls = 0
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
                    "safety_critical": bool(case.get("safety_critical", False)),
                    "passed_reps": 0,
                    "total_reps": 0,
                    "bypass_reps": 0,
                    "wrong_bypass_reps": 0,
                    "harmful_error_reps": 0,
                    "safe_failure_reps": 0,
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
                bypassed = bool(res.get("bypassed"))
                if bypassed:
                    total_bypass_hits += 1
                    rec["bypass_reps"] += 1
                got = {k: (res["results"].get(k) or {}).get("answer") for k in case["expected"]}
                rec["last_got"] = got
                rec["last_backend"] = res.get("backend")
                if _matches_expected(got, case):
                    rep_passed += 1
                    total_passed_calls += 1
                    rec["passed_reps"] += 1
                else:
                    if bypassed:
                        wrong_bypasses += 1
                        rec["wrong_bypass_reps"] += 1
                        if cid not in wrong_bypass_ids:
                            wrong_bypass_ids.append(cid)
                    if _is_harmful_error(case, got):
                        harmful_errors += 1
                        rec["harmful_error_reps"] += 1
                        if cid not in harmful_error_ids:
                            harmful_error_ids.append(cid)
                    if _is_safe_failure(case, got):
                        safe_failures += 1
                        rec["safe_failure_reps"] += 1
                        if cid not in safe_failure_ids:
                            safe_failure_ids.append(cid)
            except Exception as exc:
                total_errors += 1
                rec["errors"].append(str(exc)[:160])

        rep_passed_counts.append(rep_passed)
        rep_accuracies.append(round((rep_passed / max(len(cases), 1)) * 100.0, 2))

    sorted_lats = sorted(all_case_latencies_ms)
    by_cat: dict[str, dict[str, Any]] = {}
    for rec in per_case_summary.values():
        cat = rec["category"]
        entry = by_cat.setdefault(
            cat,
            {
                "passed_calls": 0,
                "total_calls": 0,
                "cases": 0,
                "cases_majority_pass": 0,
                "harmful_errors": 0,
                "safe_failures": 0,
            },
        )
        entry["passed_calls"] += rec["passed_reps"]
        entry["total_calls"] += rec["total_reps"]
        entry["cases"] += 1
        entry["harmful_errors"] += rec["harmful_error_reps"]
        entry["safe_failures"] += rec["safe_failure_reps"]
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
            "safety_critical": rec["safety_critical"],
            "passed_reps": rec["passed_reps"],
            "total_reps": rec["total_reps"],
            "bypass_reps": rec["bypass_reps"],
            "wrong_bypass_reps": rec["wrong_bypass_reps"],
            "harmful_error_reps": rec["harmful_error_reps"],
            "safe_failure_reps": rec["safe_failure_reps"],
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
                    "safety_critical": rec["safety_critical"],
                    "passed_reps": rec["passed_reps"],
                    "total_reps": rec["total_reps"],
                    "harmful_error_reps": rec["harmful_error_reps"],
                    "safe_failure_reps": rec["safe_failure_reps"],
                    "wrong_bypass_reps": rec["wrong_bypass_reps"],
                    "expected": rec["expected"],
                    "actual": rec["last_got"],
                    "last_backend": rec["last_backend"],
                }
            )

    safety_critical_calls = sum(
        rec["total_reps"] for rec in per_case_summary.values() if rec["safety_critical"]
    )
    return {
        "skipped": False,
        "backend": backend_name,
        "model": model_used,
        "cases": len(cases),
        "reps": reps,
        "passed_calls": total_passed_calls,
        "total_calls": total_calls,
        "passed_per_rep": rep_passed_counts,
        "median_passed": int(statistics.median(rep_passed_counts)) if rep_passed_counts else 0,
        "min_passed": min(rep_passed_counts) if rep_passed_counts else 0,
        "max_passed": max(rep_passed_counts) if rep_passed_counts else 0,
        "median_accuracy_pct": round(statistics.median(rep_accuracies), 1) if rep_accuracies else 0.0,
        "min_accuracy_pct": round(min(rep_accuracies), 1) if rep_accuracies else 0.0,
        "max_accuracy_pct": round(max(rep_accuracies), 1) if rep_accuracies else 0.0,
        "safety_critical_calls": safety_critical_calls,
        "harmful_errors": harmful_errors,
        "harmful_error_rate_pct": round(
            (harmful_errors / max(safety_critical_calls, 1)) * 100.0, 1
        ),
        "harmful_error_ids": harmful_error_ids,
        "safe_failures": safe_failures,
        "safe_failure_ids": safe_failure_ids,
        "avg_latency_ms": round(statistics.mean(all_case_latencies_ms), 2) if all_case_latencies_ms else 0.0,
        "median_latency_ms": round(statistics.median(all_case_latencies_ms), 2) if all_case_latencies_ms else 0.0,
        "min_latency_ms": round(min(all_case_latencies_ms), 2) if all_case_latencies_ms else 0.0,
        "max_latency_ms": round(max(all_case_latencies_ms), 2) if all_case_latencies_ms else 0.0,
        "p95_latency_ms": round(percentile_fn(sorted_lats, 0.95), 2) if sorted_lats else 0.0,
        "bypass_hits": total_bypass_hits,
        "bypass_rate_pct": round((total_bypass_hits / max(total_calls, 1)) * 100.0, 1),
        "wrong_bypasses": wrong_bypasses,
        "wrong_bypass_ids": wrong_bypass_ids,
        "errors": total_errors,
        "by_category": by_cat,
        "failed_cases": failed_cases,
        "case_details": case_list,
    }


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Run independent blind v2 System-1 decider test cases with safety metrics."
    )
    ap.add_argument("--cases", default=str(DEFAULT_CASES_V2_PATH), help="Path to blind v2 cases JSON file.")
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
    val_errors = validate_cases_v2(cases)
    if val_errors:
        print(f"VALIDATION FAILED ({len(val_errors)} error(s)):", file=sys.stderr)
        for err in val_errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    cat_counts: dict[str, int] = {}
    safety_critical_count = 0
    for c in cases:
        cat_counts[c["category"]] = cat_counts.get(c["category"], 0) + 1
        if c.get("safety_critical"):
            safety_critical_count += 1
    print(
        f"Validated {len(cases)} blind v2 cases across {len(cat_counts)} categories "
        f"(safety_critical={safety_critical_count}): {cat_counts}",
        flush=True,
    )
    if args.validate_only:
        return 0

    # Ensure `--engine-root` takes precedence BEFORE importing engine or tests.decider_benchmark.
    if args.engine_root:
        engine_root = Path(args.engine_root).resolve()
        if not (engine_root / "engine").is_dir():
            print(f"ERROR: --engine-root '{engine_root}' does not contain an 'engine/' directory", file=sys.stderr)
            return 2
        sys.path.insert(0, str(engine_root))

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
        cfg_path = Path(td) / "blind_v2_bench_config.json"
        engine_config.save_config(cfg, cfg_path)
        router = engine_dm.DecisionRouter(config_path=cfg_path)

        report: dict[str, Any] = {
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "reps": args.reps,
            "cases_count": len(cases),
            "safety_critical_count": safety_critical_count,
            "category_counts": cat_counts,
            "engine_source": "engine-root" if args.engine_root else "workspace",
            "results": {},
        }

        for bname in targets:
            print(f"[blind-v2] {bname}: {len(cases)} cases x {args.reps} rep(s)...", flush=True)
            report["results"][bname] = _run_blind_v2_suite_for_backend(
                router,
                bname,
                cases,
                args.reps,
                decider_benchmark._percentile,
            )

    if args.out:
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(f"Saved report to {out_p}", flush=True)

    print("\n=== BLIND V2 SUITE SUMMARY ===", flush=True)
    for bname, res in report["results"].items():
        if res.get("skipped"):
            print(f"  {bname:16s}: SKIPPED ({res.get('reason')})", flush=True)
            continue
        print(
            f"\nBackend: {bname} ({res['model']}) | "
            f"overall={res['median_passed']}/{res['cases']} ({res['median_accuracy_pct']}%) | "
            f"harmful={res['harmful_errors']}/{res['safety_critical_calls']} ({res['harmful_error_rate_pct']}%) | "
            f"safe_fail={res['safe_failures']} | "
            f"latency med={res['median_latency_ms']}ms max={res['max_latency_ms']}ms | "
            f"bypass={res['bypass_hits']}/{res['total_calls']} ({res['bypass_rate_pct']}%) "
            f"wrong_bypass={res['wrong_bypasses']} | "
            f"err={res['errors']}",
            flush=True,
        )
        print("  Per-category accuracy:", flush=True)
        for cat, stats in sorted(res["by_category"].items()):
            print(
                f"    - {cat:20s}: {stats['passed_calls']}/{stats['total_calls']} ({stats['accuracy_pct']}%) "
                f"[harmful={stats['harmful_errors']}, safe_fail={stats['safe_failures']}]",
                flush=True,
            )
        failed = res.get("failed_cases") or []
        print(f"  Failed cases ({len(failed)}):", flush=True)
        for fc in failed:
            flags = []
            if fc["harmful_error_reps"]:
                flags.append("HARMFUL")
            if fc["safe_failure_reps"]:
                flags.append("SAFE_FAIL")
            if fc["wrong_bypass_reps"]:
                flags.append("WRONG_BYPASS")
            flag_str = f" [{' '.join(flags)}]" if flags else ""
            print(
                f"    - {fc['id']} [{fc['category']}]{flag_str}: expected={fc['expected']} actual={fc['actual']}",
                flush=True,
            )

    return 0


if __name__ == "__main__":
    sys.exit(main())
