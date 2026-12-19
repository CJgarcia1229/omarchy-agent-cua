"""Discovery and launching of the runnable real-app examples under examples/ (CLI: `omarchy-agent-cua example`)."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

EXAMPLES_DIR = Path(__file__).resolve().parent.parent / "examples"
MANIFEST = "example.json"


def load_examples(root: Path | None = None) -> dict[str, dict[str, Any]]:
    """{name: manifest} for every examples/<name>/example.json that has a run.py next to it."""
    base = root or EXAMPLES_DIR
    out: dict[str, dict[str, Any]] = {}
    if not base.is_dir():
        return out
    for d in sorted(p for p in base.iterdir() if p.is_dir()):
        mf = d / MANIFEST
        if not mf.is_file() or not (d / "run.py").is_file():
            continue
        try:
            data = json.loads(mf.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        data.setdefault("name", d.name)
        data["path"] = str(d)
        out[d.name] = data
    return out


def missing_requirements(
    manifest: dict[str, Any],
    *,
    record: bool = False,
    which: Callable[[str], str | None] = shutil.which,
) -> list[str]:
    """Names of apps / tools the example needs that are not installed (empty list = ready to run)."""
    req = manifest.get("requires") or {}
    missing: list[str] = []
    for group in req.get("any_of") or []:
        group = [str(g) for g in group]
        if group and not any(which(g) for g in group):
            missing.append(" or ".join(group))
    for cmd in req.get("commands") or []:
        if not which(str(cmd)):
            missing.append(str(cmd))
    if record:
        for cmd in req.get("record_commands") or []:
            if not which(str(cmd)):
                missing.append(str(cmd))
    return missing


def skip_message(missing: list[str]) -> str:
    return f"skipped: {missing[0]} not installed" + (f" (also missing: {', '.join(missing[1:])})" if len(missing) > 1 else "")


def list_examples(*, which: Callable[[str], str | None] = shutil.which, root: Path | None = None) -> list[dict[str, Any]]:
    rows = []
    for name, mf in load_examples(root).items():
        missing = missing_requirements(mf, which=which)
        rows.append(
            {
                "name": name,
                "title": mf.get("title", ""),
                "summary": mf.get("summary", ""),
                "apps": mf.get("apps", []),
                "approx_seconds": mf.get("approx_seconds"),
                "network": bool(mf.get("network")),
                "status": "ready" if not missing else skip_message(missing),
            }
        )
    return rows


def run_example(
    name: str,
    *,
    record: str | None = None,
    extra_args: list[str] | None = None,
    which: Callable[[str], str | None] = shutil.which,
    root: Path | None = None,
    runner: Callable[..., Any] = subprocess.call,
) -> tuple[int, str]:
    """Run one example. Returns (exit_code, message). A missing app is a skip (exit 0), never a crash."""
    examples = load_examples(root)
    if name not in examples:
        return 2, f"unknown example {name!r}; available: {', '.join(examples) or 'none'}"
    mf = examples[name]
    missing = missing_requirements(mf, record=bool(record), which=which)
    if missing:
        return 0, skip_message(missing)
    cmd = [sys.executable, str(Path(mf["path"]) / "run.py")]
    if record:
        cmd += ["--record", str(record)]
    cmd += list(extra_args or [])
    return int(runner(cmd)), "ran"
