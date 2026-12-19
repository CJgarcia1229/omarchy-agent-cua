#!/usr/bin/env python3
"""
Regenerate assets/benchmarks.png from the committed raw JSON files in benchmarks/.

Every bar is read from a JSON file; nothing is typed in by hand. Sources:
  before (original single-run-era code, n=5): e2e_core.json, e2e_scaling.json
  after  (final code, n=5):                   final_e2e.json, final_scaling.json
  decider blind set (80 cases, n=1):          decider_blind_v2_baseline.json, decider_blind_v2_after.json
  environment text only:                      results.json

Usage:
  python3 scripts/render_benchmarks_chart.py [benchmarks_dir] [out_png]
Defaults: benchmarks  assets/benchmarks.png
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

BEFORE = "#7d8fa3"
AFTER = "#2ad192"
BAD = "#ee6c72"
TXT = "#eaf7f1"


def load(d: Path, name: str) -> dict:
    return json.loads((d / name).read_text(encoding="utf-8"))


def stat(row: dict, key: str) -> tuple[float, float, float]:
    s = row[key]
    return float(s["median"]), float(s["min"]), float(s["max"])


def style(ax, title: str, xlabel: str) -> None:
    ax.set_title(title, fontsize=10, color=AFTER, pad=8, loc="left")
    ax.set_xlabel(xlabel, fontsize=8)
    ax.grid(axis="x", color="#22302b", linestyle="--", linewidth=0.7, alpha=0.8)
    ax.set_axisbelow(True)
    ax.tick_params(labelsize=8.5)


def paired_bars(ax, labels, before, after, metric_key, unit_div, fmt):
    """before/after = list of row dicts (or None). Draw grouped horizontal bars with min-max whiskers."""
    y = np.arange(len(labels))
    h = 0.36
    xmax = 0.0
    for i, (b, a) in enumerate(zip(before, after)):
        for off, row, col, tag in ((-h / 2, b, BEFORE, "before"), (h / 2, a, AFTER, "after")):
            if row is None:
                continue
            med, mn, mx = (v / unit_div for v in stat(row, metric_key))
            ax.barh(i + off, med, height=h, color=col, edgecolor="none",
                    xerr=[[max(0, med - mn)], [max(0, mx - med)]],
                    error_kw={"ecolor": "#d8e6df", "elinewidth": 0.9, "capsize": 2})
            xmax = max(xmax, mx)
            ax.text(mx + 0.01 * max(xmax, 1), i + off, f"{fmt(med)}  ({row['passed']}/{row['reps']})",
                    va="center", ha="left", fontsize=7.4, color=TXT)
    ax.set_yticks(y)
    ax.set_yticklabels(labels, fontsize=8.5)
    ax.invert_yaxis()
    ax.set_xlim(0, xmax * 1.45)


def render(bench_dir: Path, out_path: Path) -> None:
    e2e_b = load(bench_dir, "e2e_core.json")["rows"]
    e2e_a = load(bench_dir, "final_e2e.json")["rows"]
    sc_b = load(bench_dir, "e2e_scaling.json")["rows"]
    sc_a = load(bench_dir, "final_scaling.json")["rows"]
    blind_b = load(bench_dir, "decider_blind_v2_baseline.json")
    blind_a = load(bench_dir, "decider_blind_v2_after.json")
    env = load(bench_dir, "results.json").get("environment") or {}
    n_reps = int(load(bench_dir, "final_e2e.json").get("reps", 5))
    date_a = load(bench_dir, "final_e2e.json")["timestamp"][:10]

    plt.rcParams.update({
        "figure.facecolor": "#0b0e11", "axes.facecolor": "#12171c", "axes.edgecolor": "#273530",
        "axes.labelcolor": "#d8e6df", "xtick.color": "#b4c8bf", "ytick.color": "#d8e6df",
        "text.color": "#e6f2ec", "font.family": "monospace",
    })
    fig, axes = plt.subplots(2, 2, figsize=(17, 10.5), dpi=150)
    fig.subplots_adjust(left=0.11, right=0.97, top=0.88, bottom=0.12, wspace=0.50, hspace=0.50)
    fig.suptitle(
        f"omarchy-agent-cua: measured results, before vs after the performance work ({date_a})",
        fontsize=13, fontweight="bold", color="#e8f5ef", y=0.965)
    fig.text(0.5, 0.925,
             f"Grey = original code, green = final code. Bars are medians, whiskers are min to max, label shows median and passes/runs. "
             f"n={n_reps} per row. One machine, shared and under load: speed-ups are indicative.",
             ha="center", fontsize=8.6, color="#b4c8bf")

    # --- Panel 1 and 2: single-agent flows, hybrid decider ---
    flows = [("gtk4", "GTK4 form\n(Tier 1)"), ("dark_ocr", "Dark canvas OCR\n(Tier 1)"),
             ("qt6", "Qt6 form\n(sandbox)"), ("chrome", "Chrome local page\n(sandbox)")]
    labels = [lab for _, lab in flows]
    b_rows = [e2e_b.get(f"{k}:hybrid") for k, _ in flows]
    a_rows = [e2e_a.get(f"{k}:hybrid") for k, _ in flows]
    ax = axes[0, 0]
    paired_bars(ax, labels, b_rows, a_rows, "act_elapsed_ms", 1000.0, lambda v: f"{v:.2f}s")
    style(ax, "1. Action loop time (one cua_act call, hybrid decider)", "seconds, lower is better")
    ax = axes[0, 1]
    paired_bars(ax, labels, b_rows, a_rows, "total_wall_ms", 1000.0, lambda v: f"{v:.2f}s")
    style(ax, "2. Total time (app launch + cua_act + verify, hybrid)", "seconds, lower is better")

    # --- Panel 3: concurrency scaling ---
    ax = axes[1, 0]
    counts = [3, 4, 5, 6, 8]
    labels3 = [f"{n} agents" for n in counts]
    b3 = [(sc_b.get(f"concurrent{n}:hybrid") or e2e_b.get(f"concurrent{n}:hybrid")) for n in counts]
    a3 = [sc_a.get(f"concurrent{n}:hybrid") for n in counts]
    paired_bars(ax, labels3, b3, a3, "total_wall_ms", 1000.0, lambda v: f"{v:.1f}s")
    style(ax, "3. Concurrent agents (2 Tier-1 GTK4 + rest Qt6 sandboxes)",
          "batch wall time, seconds, lower is better (no original run for 8 agents)")

    # --- Panel 4: decider test set (written in the same session as the scorer rewrite) ---
    ax = axes[1, 1]
    backends = [("local-heuristic", "Rule-based scorer\n(offline)"), ("hybrid", "Hybrid (needs cloud key;\nno key = rules row)"),
                ("typesafe-jev", "Cloud model alone\n(unchanged)")]
    total = int(blind_a["cases_count"])
    crit = int(blind_a["safety_critical_count"])
    y = np.arange(len(backends))
    h = 0.36
    for i, (key, _) in enumerate(backends):
        for off, src, col in ((-h / 2, blind_b, BEFORE), (h / 2, blind_a, AFTER)):
            r = src["results"][key]
            ax.barh(i + off, r["passed_calls"], height=h, color=col, edgecolor="none")
            ax.barh(i + off, r["harmful_errors"], height=h * 0.45, color=BAD, edgecolor="none")
            ax.text(r["passed_calls"] + 0.8, i + off,
                    f"{r['passed_calls']}/{r['total_calls']} right, {r['harmful_errors']} harmful",
                    va="center", ha="left", fontsize=7.4, color=TXT)
    ax.set_yticks(y)
    ax.set_yticklabels([lab for _, lab in backends], fontsize=8.5)
    ax.invert_yaxis()
    ax.set_xlim(0, total * 1.4)
    style(ax, f"4. Decider accuracy, {total}-case set, tuned-on (n=1, {crit} safety-critical)",
          "correct out of 80 (red = harmful). Measured at 847debf; offline row re-run on current tree, unchanged")

    fig.text(0.5, 0.025,
             f"Environment: {env.get('cpu', '')} · {env.get('ram', '')} · Hyprland {env.get('hyprland', '')} · cua-driver {env.get('cua_driver', '')}. "
             "No vision-loop baseline was measured, so no comparison to vision agents is made.\n"
             "Sources: e2e_core, final_e2e, e2e_scaling, final_scaling, decider_blind_v2_baseline, decider_blind_v2_after (benchmarks/*.json).",
             ha="center", va="bottom", fontsize=7.6, color="#9ab0a6", linespacing=1.4)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=150, facecolor=fig.get_facecolor())
    plt.close(fig)
    print(f"Saved chart to {out_path}")


def main() -> int:
    bench = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("benchmarks")
    out = Path(sys.argv[2]) if len(sys.argv) > 2 else Path("assets/benchmarks.png")
    render(bench, out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
