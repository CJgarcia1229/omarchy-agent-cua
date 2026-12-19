#!/usr/bin/env python3
"""Run every real-app example N times and write benchmarks/real_world_examples.json.

Each example prints one `EXAMPLE_RESULT {json}` line (pass, seconds, native_fallback_steps, ...). A missing app is
reported as skipped, not failed. Nothing personal is written: only case names, counts and timings.

  python3 scripts/run_examples.py --reps 3 [--only freecad-box-stl] [--record-dir /tmp/showcase]
"""
from __future__ import annotations

import argparse
import datetime
import json
import statistics
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from engine import examples as ex  # noqa: E402

APPS = {
    "webapp-qa": "Chromium (local test web app)",
    "web-lookup": "Chromium (public website)",
    "freecad-box-stl": "FreeCAD",
    "blender-render": "Blender",
    "orca-slice-stl": "OrcaSlicer",
    "three-errands": "Audacity + omacalc + omawrite",
}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--only", action="append")
    ap.add_argument("--record-dir", help="record the first run of each case to <dir>/<case>/clip.mp4")
    ap.add_argument("--out", default=str(ROOT / "benchmarks" / "real_world_examples.json"))
    args = ap.parse_args()
    rows = []
    for item in ex.list_examples(root=ROOT / "examples"):
        name = item["name"]
        if args.only and name not in args.only:
            continue
        runs = []
        skipped = None
        for i in range(args.reps):
            cmd = [sys.executable, str(ROOT / "bin" / "omarchy-agent-cua"), "example", "run", name]
            if args.record_dir and i == 0:
                d = Path(args.record_dir) / name
                d.mkdir(parents=True, exist_ok=True)
                cmd += ["--record", str(d / "clip.mp4")]
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=1500)
            out = p.stdout + p.stderr
            if "skipped:" in out and "EXAMPLE_RESULT" not in out:
                skipped = out.strip().splitlines()[-1]
                break
            res = None
            for line in out.splitlines():
                if line.startswith("EXAMPLE_RESULT "):
                    res = json.loads(line[len("EXAMPLE_RESULT "):])
            runs.append(res or {"pass": False, "seconds": None, "native_fallback_steps": None})
            print(f"{name} run {i + 1}/{args.reps}: {'PASS' if runs[-1]['pass'] else 'FAIL'} {runs[-1].get('seconds')}s", flush=True)
        if skipped:
            rows.append({"case": name, "app": APPS.get(name, name), "verdict": "skipped", "note": skipped,
                         "date": datetime.date.today().isoformat()})
            continue
        passes = sum(1 for r in runs if r["pass"])
        secs = [r["seconds"] for r in runs if r.get("seconds") is not None]
        fb = [r["native_fallback_steps"] for r in runs if r.get("native_fallback_steps") is not None]
        fb_med = int(statistics.median(fb)) if fb else None
        if passes == 0:
            verdict = "fails"
        elif passes < len(runs):
            verdict = "flaky"
        elif fb_med == 0:
            verdict = "works_natively"
        else:
            verdict = "works_with_fallbacks"
        rows.append({"case": name, "app": APPS.get(name, name), "verdict": verdict, "passes": passes, "runs": len(runs),
                     "median_seconds": round(statistics.median(secs), 1) if secs else None,
                     "steps_needing_fallback": fb_med, "date": datetime.date.today().isoformat()})
    Path(args.out).write_text(json.dumps(rows, indent=2) + "\n")
    print(json.dumps(rows, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
