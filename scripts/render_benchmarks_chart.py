#!/usr/bin/env python3
"""
Regenerate assets/benchmarks.png directly from committed raw JSON results
(benchmarks/results.json).

Usage:
  python3 scripts/render_benchmarks_chart.py benchmarks/results.json assets/benchmarks.png
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np


def render_chart(results_path: Path, out_path: Path) -> None:
    data = json.loads(results_path.read_text(encoding="utf-8"))

    plt.rcParams.update(
        {
            "figure.facecolor": "#0b0e11",
            "axes.facecolor": "#12171c",
            "axes.edgecolor": "#273530",
            "axes.labelcolor": "#d8e6df",
            "xtick.color": "#b4c8bf",
            "ytick.color": "#d8e6df",
            "text.color": "#e6f2ec",
            "font.family": "monospace",
        }
    )

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(16.0, 6.8), dpi=180)
    fig.subplots_adjust(left=0.14, right=0.97, top=0.83, bottom=0.16, wspace=0.58)

    meta = data.get("environment") or {}
    date_str = data.get("date", "")
    fig.suptitle(
        f"omarchy-agent-cua — Measured System-1 & Live Isolated E2E Benchmarks ({date_str}, n=5 reps)",
        fontsize=12.0,
        fontweight="bold",
        color="#e8f5ef",
        y=0.95,
    )

    # ------------------------------------------------------------------
    # Left panel: System-1 Decision Suite (8 Tuned + 36 Held-Out, n=5)
    # ------------------------------------------------------------------
    dec_block = data.get("decider_benchmark") or {}
    dec_tuned = dec_block.get("tuned") or {}
    dec_held = dec_block.get("held_out") or {}
    dec_reps = int(dec_block.get("reps") or 5)

    backend_specs = [
        ("local-heuristic", "Local-Heuristic\n(heuristic-v1, offline)", "#4aa8ff"),
        ("hybrid", "Hybrid\n(heuristic + jev-1.14.0)", "#2ad192"),
        ("typesafe-jev", "TypeSafe Jev\n(jev-1.14.0 HTTPS)", "#8b7cf6"),
    ]
    labels_l: list[str] = []
    meds_l: list[float] = []
    err_l_low: list[float] = []
    err_l_high: list[float] = []
    ann_l: list[str] = []
    cols_l: list[str] = []

    for key, label, color in backend_specs:
        ht = dec_tuned.get(key) or {}
        ho = dec_held.get(key) or {}
        if ho.get("skipped") or not ho:
            continue
        med_ms = float(ho.get("median_latency_ms") or 0.0)
        avg_ms = float(ho.get("avg_latency_ms") or 0.0)
        p95_ms = float(ho.get("p95_latency_ms") or med_ms)
        mn_ms = float(ho.get("min_latency_ms") or med_ms)
        t_pass = int(ht.get("median_passed") or 0)
        t_tot = int(ht.get("cases") or 8)
        h_pass = int(ho.get("median_passed") or 0)
        h_tot = int(ho.get("cases") or 36)
        h_pct = float(ho.get("median_accuracy_pct") or 0.0)
        bp_pct = float(ho.get("bypass_rate_pct") or 0.0)
        labels_l.append(label)
        meds_l.append(avg_ms)
        err_l_low.append(max(0.0, avg_ms - mn_ms))
        err_l_high.append(max(0.0, p95_ms - avg_ms))
        cols_l.append(color)
        ann_l.append(
            f"avg {avg_ms:.1f} ms (med {med_ms:.1f})\n"
            f"Tuned {t_pass}/{t_tot} · Held-out {h_pass}/{h_tot} ({h_pct:.1f}%)\n"
            f"Fast-path bypass: {bp_pct:.1f}%"
        )

    y1 = np.arange(len(labels_l))
    bars1 = ax1.barh(
        y1,
        meds_l,
        color=cols_l,
        height=0.50,
        edgecolor="none",
    )
    ax1.set_yticks(y1)
    ax1.set_yticklabels(labels_l, fontsize=8.4)
    ax1.invert_yaxis()
    ax1.set_xlabel(f"Mean Held-Out Decision Latency (ms, lower is better · 36 cases × n={dec_reps})", fontsize=8.2)
    ax1.set_title(f"System-1 Decision Suite (8 Tuned + 36 Held-Out · n={dec_reps})", fontsize=9.6, color="#2ad192", pad=10)
    ax1.grid(axis="x", color="#22302b", linestyle="--", linewidth=0.7, alpha=0.8)
    ax1.set_axisbelow(True)
    max_x1 = max(meds_l) if meds_l else 100.0
    ax1.set_xlim(0, max_x1 * 2.55)

    for bar, txt in zip(bars1, ann_l):
        ax1.text(
            bar.get_width() + max_x1 * 0.04,
            bar.get_y() + bar.get_height() / 2,
            txt,
            va="center",
            ha="left",
            fontsize=7.6,
            fontweight="bold",
            color="#eaf7f1",
        )

    # ------------------------------------------------------------------
    # Right panel: Live Isolated E2E Wall Times (Median + min-max, n=5)
    # ------------------------------------------------------------------
    e2e_rows = data.get("e2e_rows") or {}
    e2e_specs = [
        ("chrome:hybrid", "Chrome 6-Step (Hybrid)", "#2ad192"),
        ("chrome:local-heuristic", "Chrome 6-Step (Local)", "#4aa8ff"),
        ("chrome:typesafe-jev", "Chrome 6-Step (Jev · FAIL)", "#ee6c72"),
        ("dark_ocr:hybrid", "Dark Canvas OCR (Hybrid)", "#f5a623"),
        ("gtk4:local-heuristic", "GTK4 4-Step (Local)", "#4aa8ff"),
        ("gtk4:hybrid", "GTK4 4-Step (Hybrid)", "#2ad192"),
        ("qt6:hybrid", "Qt6 GPU Sandbox (Hybrid)", "#8b7cf6"),
        ("concurrent3:hybrid", "3 Agents Parallel (Hybrid)", "#2ad192"),
        ("concurrent4:hybrid", "4 Agents Parallel (Hybrid)", "#4aa8ff"),
        ("concurrent5:hybrid", "5 Agents Parallel (Hybrid)", "#f5a623"),
        ("concurrent6:hybrid", "6 Agents Parallel (Hybrid)", "#ee6c72"),
    ]

    labels_r: list[str] = []
    med_s: list[float] = []
    err_low: list[float] = []
    err_high: list[float] = []
    pass_txt: list[str] = []
    cols_r: list[str] = []

    for key, label, color in e2e_specs:
        row = e2e_rows.get(key)
        if not row or not row.get("act_elapsed_ms"):
            continue
        st = row["act_elapsed_ms"]
        med = float(st["median"]) / 1000.0
        mn = float(st["min"]) / 1000.0
        mx = float(st["max"]) / 1000.0
        labels_r.append(label)
        med_s.append(med)
        err_low.append(max(0.0, med - mn))
        err_high.append(max(0.0, mx - med))
        pass_txt.append(f"{med:.2f}s ({row['passed']}/{row['reps']})")
        cols_r.append(color)

    y2 = np.arange(len(labels_r))
    bars2 = ax2.barh(
        y2,
        med_s,
        xerr=[err_low, err_high],
        color=cols_r,
        height=0.60,
        edgecolor="none",
        error_kw={"ecolor": "#d8e6df", "elinewidth": 1.0, "capsize": 2.5},
    )
    ax2.set_yticks(y2)
    ax2.set_yticklabels(labels_r, fontsize=8.0)
    ax2.invert_yaxis()
    ax2.set_xlabel("Median Wall Time (s, min–max whiskers · n=5; act time single-agent, batch parallel)", fontsize=7.6)
    ax2.set_title("Live Isolated Desktop E2E & Concurrency (n=5 reps)", fontsize=9.6, color="#2ad192", pad=10)
    ax2.grid(axis="x", color="#22302b", linestyle="--", linewidth=0.7, alpha=0.8)
    ax2.set_axisbelow(True)
    max_x2 = max((m + h for m, h in zip(med_s, err_high)), default=10.0)
    ax2.set_xlim(0, max_x2 * 1.32)

    for bar, eh, txt in zip(bars2, err_high, pass_txt):
        ax2.text(
            bar.get_width() + eh + max_x2 * 0.02,
            bar.get_y() + bar.get_height() / 2,
            txt,
            va="center",
            ha="left",
            fontsize=7.8,
            fontweight="bold",
            color="#eaf7f1",
        )

    hw_note = (
        f"Environment: {meta.get('cpu', '')} · {meta.get('gpu', '')} · {meta.get('ram', '')}\n"
        f"Software: {meta.get('os', '')} · Hyprland {meta.get('hyprland', '')} · cua-driver {meta.get('cua_driver', '')} · "
        f"Chrome {meta.get('chrome', '')} · No vision-loop baseline measured (see docs/BENCHMARKS.md)"
    )
    fig.text(0.5, 0.025, hw_note, ha="center", va="bottom", fontsize=7.2, color="#9ab0a6", linespacing=1.35)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=180, facecolor=fig.get_facecolor())
    plt.close(fig)
    print(f"Saved chart to {out_path}")


def main() -> int:
    if len(sys.argv) < 3:
        print("Usage: render_benchmarks_chart.py <benchmarks/results.json> <assets/benchmarks.png>", file=sys.stderr)
        return 2
    render_chart(Path(sys.argv[1]), Path(sys.argv[2]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
