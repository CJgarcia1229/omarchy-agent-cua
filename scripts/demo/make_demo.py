#!/usr/bin/env python3
"""
Build the demo video from real agent runs. Nothing is staged: the picture is the desk recording and the column beside
it is the agent's own tool calls from the same run's log, on the same clock.

  AGENT_DESK_RECORD=/tmp/rec tests/agent/run.py freecad --logs /tmp/rec
  scripts/demo/make_demo.py spec.json assets/demo.mp4

spec.json: {"title": "...", "sub": "...", "end": ["...", ...], "runs": [{"clip", "log", "goal", "result", "seconds", "from"?, "until"?}]}
`seconds` is the time on screen; the speed-up needed for it is worked out and shown.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

W, H, FPS = 1280, 720, 30
BG, FG, DIM, ACC, OK = (14, 15, 17), (240, 240, 238), (150, 153, 158), (255, 178, 71), (120, 214, 142)
CW, CH = 944, 590
CX, CY = 24, 106


def font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    name = subprocess.run(["fc-match", "-f", "%{file}", "sans:bold" if bold else "sans"], capture_output=True, text=True).stdout
    return ImageFont.truetype(name, size)


F = {k: font(*v) for k, v in {"goal": (27, True), "small": (17,), "step": (16,), "stepb": (16, True), "clock": (40, True), "title": (62, True), "sub": (28,), "end": (25,)}.items()}


def wrap(d: ImageDraw.ImageDraw, text: str, f: ImageFont.FreeTypeFont, width: int, rows: int) -> list[str]:
    out, cur = [], ""
    for w in text.split():
        if d.textlength(f"{cur} {w}".strip(), font=f) <= width:
            cur = f"{cur} {w}".strip()
        else:
            out.append(cur)
            cur = w
    out.append(cur)
    if len(out) > rows:
        out = out[:rows]
        while d.textlength(out[-1] + "…", font=f) > width:
            out[-1] = out[-1][:-1]
        out[-1] += "…"
    return out


def label(call: dict) -> str:
    a = call["input"]
    if call["name"].endswith("desk_open"):
        return f"open {a.get('app', '')}".replace("http://", "")
    if call["name"].endswith("desk_do"):
        bits = []
        for s in a.get("steps", []):
            if not isinstance(s, dict):
                continue
            v = next((k for k in ("click", "type", "key", "copy", "scroll", "drag", "wait_file", "wait_gone", "wait", "move", "focus") if k in s), "")
            x = s.get(v)
            if v == "type":
                bits.append(f"type {str(x)[-26:]}")
            elif v in ("click", "key") and isinstance(x, str):
                bits.append(f"{v} {x}")
            elif v == "click":
                bits.append("click")
            elif v == "wait_file":
                bits.append("wait for file")
            elif v in ("drag", "scroll", "copy"):
                bits.append(v)
        return ", ".join(bits) or "look"
    return call["name"].split("desk_")[-1]


def load(run: dict) -> tuple[list[tuple[float, str, int]], float]:
    """Calls as (seconds on the clip's clock, text, step count)."""
    t0 = None
    calls = []
    for line in Path(run["log"]).read_text().splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if "_t0" in e:
            t0 = e["_t0"]
        for c in (e.get("message") or {}).get("content") or []:
            if isinstance(c, dict) and c.get("type") == "tool_use":
                calls.append((e["_t"], label(c), len(c["input"].get("steps", []) or [1])))
    started = json.loads(Path(run["clip"] + ".json").read_text())["started"]
    return [(t0 + t - started, s, n) for t, s, n in calls], started


def main() -> None:
    spec = json.loads(Path(sys.argv[1]).read_text())
    out = sys.argv[2]
    enc = subprocess.Popen(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-", "-pix_fmt", "yuv420p", "-crf", "20", "-preset", "slow", "-movflags", "+faststart", out], stdin=subprocess.PIPE)

    def card(lines: list[tuple[str, str, tuple[int, int, int]]], secs: float) -> None:
        im = Image.new("RGB", (W, H), BG)
        d = ImageDraw.Draw(im)
        hs = [F[f].size * 1.45 for _, f, _ in lines]
        y = (H - sum(hs)) / 2
        for (t, f, c), h in zip(lines, hs):
            d.text(((W - d.textlength(t, font=F[f])) / 2, y), t, font=F[f], fill=c)
            y += h
        for _ in range(int(secs * FPS)):
            enc.stdin.write(im.tobytes())

    card([(spec["title"], "title", FG), (spec["sub"], "sub", DIM)], 2.6)
    for run in spec["runs"]:
        calls, _ = load(run)
        dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", run["clip"]], capture_output=True, text=True).stdout)
        skip = run.get("from", 0.0)  # the desk is black until the app's first window
        dur = min(dur, run.get("until", dur)) - skip
        speed = max(1.0, dur / run["seconds"])
        dec = subprocess.Popen(["ffmpeg", "-v", "error", "-ss", str(skip), "-i", run["clip"], "-t", str(dur), "-vf", f"setpts=PTS/{speed},fps={FPS},scale={CW}:{CH}:flags=lanczos", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], stdout=subprocess.PIPE)
        n, frame = 0, None
        total = int(dur / speed * FPS)
        hold = int(1.6 * FPS)
        base = Image.new("RGB", (W, H), BG)
        d = ImageDraw.Draw(base)
        d.text((CX, 14), "You say", font=F["small"], fill=DIM)
        for i, ln in enumerate(wrap(d, run["goal"], F["goal"], W - 2 * CX, 2)):
            d.text((CX, 34 + i * 33), ln, font=F["goal"], fill=FG)
        sx = CX + CW + 18
        while n < total + hold:
            raw = dec.stdout.read(CW * CH * 3) if n < total else b""
            if len(raw) == CW * CH * 3:
                frame = Image.frombytes("RGB", (CW, CH), raw)
            if frame is None:
                break
            t = skip + min(n, total) / FPS * speed
            im = base.copy()
            d = ImageDraw.Draw(im)
            im.paste(frame, (CX, CY))
            d.text((sx, CY - 6), f"{t:.0f} s", font=F["clock"], fill=FG)
            d.text((sx, CY + 44), f"playing at {speed:.1f}x" if speed > 1.05 else "real time", font=F["small"], fill=DIM)
            rows: list[tuple[str, bool]] = []
            past = [c for c in calls if c[0] <= t]
            for j, (_ct, s, k) in enumerate(past[-9:]):
                now = j == len(past[-9:]) - 1
                for r in wrap(d, s, F["step"], W - sx - 16, 3):
                    rows.append((r, now))
                rows.append(("", False))
            y = CY + 84
            limit = (CH - 84 - (92 if n >= total else 0)) // 22
            for r, now in rows[-limit:]:
                d.text((sx, y), r, font=F["stepb" if now else "step"], fill=ACC if now else DIM)
                y += 22 if r else 9
            if n >= total:
                d.rectangle((sx - 6, CY + CH - 92, W - 10, CY + CH), fill=BG)
                for i, r in enumerate(wrap(d, run["result"], F["stepb"], W - sx - 16, 4)):
                    d.text((sx, CY + CH - 88 + i * 22), r, font=F["stepb"], fill=OK)
            enc.stdin.write(im.tobytes())
            n += 1
        dec.kill()
    card([(t, "title" if i == 0 else "end", FG if i == 0 else DIM) for i, t in enumerate(spec["end"])], 3.6)
    enc.stdin.close()
    enc.wait()


if __name__ == "__main__":
    main()
