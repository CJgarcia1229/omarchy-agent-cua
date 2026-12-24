#!/usr/bin/env python3
"""
Build the demo video from real agent runs. Nothing is staged: the pictures are the desks' own recordings, the lines
below them are the agent's own tool calls from the same run's log, and all of them share one clock, which starts when
the agent gets the request.

  AGENT_DESK_RECORD=/tmp/rec tests/agent/run.py freecad blender audacity --twice --jobs 1 --logs /tmp/rec
  tests/reflex.py --record /tmp/rec/reflex.mp4
  scripts/demo/make_demo.py spec.json assets/demo.mp4

spec.json: {"title": "...", "sub": "...", "end": ["...", ...], "scenes": [SCENE, ...]}
SCENE is {"runs": [{"log": "...jsonl", "name": "...", "goal": "...", "result": "...", "before"?: "...jsonl"}, up to 3], "head": "...", "note"?: "...", "seconds"?: 10}
      or {"clip": "...mp4", "head": "...", "lines": ["...", ...], "from"?: 1.5, "until"?: 9}
With `before`, the log of the first time, a bar shows how far the run is compared to that one. Scenes play in real time. With `seconds` the runs are sped up to fit, and the picture says by how much.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

W, H, FPS = 1920, 1080, 30
BG, FG, DIM, ACC, OK = (14, 15, 17), (240, 240, 238), (150, 153, 158), (255, 178, 71), (120, 214, 142)
CW, CH, GAP = 608, 380, 24  # one of three pictures side by side
TOP, BARS = 330, 890


def font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    name = subprocess.run(["fc-match", "-f", "%{file}", "sans:bold" if bold else "sans"], capture_output=True, text=True).stdout
    return ImageFont.truetype(name, size)


F = {k: font(*v) for k, v in {"head": (50, True), "name": (34, True), "goal": (25,), "step": (22,), "stepb": (22, True), "done": (30, True), "clock": (92, True), "small": (28,), "title": (92, True), "sub": (42,), "end": (38,)}.items()}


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
        if a.get("replay"):
            v = a.get("values") or {}
            new = [Path(str(x).strip()).name or str(x) for x in (v.values() if isinstance(v, dict) else v)]
            return f"do \"{a['replay']}\" again with " + ", ".join(new)
        return f"open {a.get('app', '')}".replace("http://", "")
    if call["name"].endswith("desk_do"):
        bits = []
        for s in a.get("steps", []):
            v = next((k for k in ("click", "type", "key", "copy", "scroll", "drag", "wait_file") if isinstance(s, dict) and k in s), "")
            x = s.get(v) if v else ""
            if v in ("click", "key", "type") and isinstance(x, str):
                bits.append(f"{v} {x.strip()[-26:]}")
            elif v:
                bits.append(v.replace("_", " for "))
        return ", ".join(bits) or "look"
    return f"remember it as \"{a['remember']}\"" if a.get("remember") else call["name"].split("desk_")[-1]


class Run:
    """One agent at work, on the clock that starts with its request."""

    def __init__(self, spec: dict, speed: float = 1.0):
        self.spec, self.calls, self.seconds, t0 = spec, [], 0.0, 0.0
        log = Path(spec["log"])
        for line in log.read_text().splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            t0 = e.get("_t0", t0)
            for c in (e.get("message") or {}).get("content") or []:
                if isinstance(c, dict) and c.get("type") == "tool_use":
                    self.calls.append((e["_t"], label(c)))
            if e.get("type") == "result":
                self.seconds = e["_t"]
        self.before = Run({"log": spec["before"]}) if spec.get("before") else None
        self.clip = next((log.parent / log.stem).glob("*.mp4"))
        self.starts = json.loads(Path(f"{self.clip}.json").read_text())["started"] - t0
        self.speed, self.frame, self.dec = speed, None, None

    def picture(self, t: float) -> Image.Image | None:
        if t < self.starts:
            return None
        self.dec = self.dec or play(self.clip, CW, CH, self.speed)
        raw = self.dec.stdout.read(CW * CH * 3)
        if len(raw) == CW * CH * 3:
            self.frame = Image.frombytes("RGB", (CW, CH), raw)
        return self.frame


def play(clip: Path | str, w: int, h: int, speed: float = 1.0, start: float = 0.0) -> subprocess.Popen:
    return subprocess.Popen(["ffmpeg", "-v", "error", "-ss", str(start), "-i", str(clip), "-vf", f"setpts=PTS/{speed},fps={FPS},scale={w}:{h}:flags=lanczos", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], stdout=subprocess.PIPE)


class Film:
    def __init__(self, out: str):
        self.enc = subprocess.Popen(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-", "-pix_fmt", "yuv420p", "-crf", "22", "-preset", "slow", "-movflags", "+faststart", out], stdin=subprocess.PIPE)

    def add(self, im: Image.Image, n: int = 1) -> None:
        for _ in range(n):
            self.enc.stdin.write(im.tobytes())

    def card(self, lines: list[tuple[str, str, tuple[int, int, int]]], secs: float) -> None:
        im = Image.new("RGB", (W, H), BG)
        d = ImageDraw.Draw(im)
        hs = [F[f].size * 1.5 for _, f, _ in lines]
        y = (H - sum(hs)) / 2
        for (t, f, c), h in zip(lines, hs):
            d.text(((W - d.textlength(t, font=F[f])) / 2, y), t, font=F[f], fill=c)
            y += h
        self.add(im, int(secs * FPS))

    def runs(self, scene: dict) -> None:
        long = max(Run(r).seconds for r in scene["runs"])
        speed = max(1.0, long / scene["seconds"]) if scene.get("seconds") else 1.0
        runs = [Run(r, speed) for r in scene["runs"]]
        x0 = (W - len(runs) * CW - (len(runs) - 1) * GAP) // 2
        base = Image.new("RGB", (W, H), BG)
        d = ImageDraw.Draw(base)
        d.text((x0, 40), scene["head"], font=F["head"], fill=FG)
        d.text((x0, 112), (f"played {speed:.0f}x faster" if speed > 1.05 else "real time, from the request to the answer") + scene.get("note", ""), font=F["small"], fill=DIM if speed > 1.05 else ACC)
        for i, r in enumerate(runs):
            x = x0 + i * (CW + GAP)
            d.text((x, 186), r.spec["name"], font=F["name"], fill=FG)
            for k, ln in enumerate(wrap(d, r.spec["goal"], F["goal"], CW, 2)):
                d.text((x, 236 + 34 * k), ln, font=F["goal"], fill=DIM)
            d.rectangle((x, TOP, x + CW - 1, TOP + CH - 1), fill=(26, 28, 31))
            d.text((x + 24, TOP + CH / 2 - 16), "Claude reads the request", font=F["goal"], fill=DIM)
        n, hold = 0, int(2.2 * FPS)
        while (t := n / FPS * speed) < long or hold:
            hold -= t >= long
            im = base.copy()
            d = ImageDraw.Draw(im)
            clock = f"{min(t, long):.0f} s"
            d.text((W - x0 - d.textlength(clock, font=F["clock"]), 40), clock, font=F["clock"], fill=FG)
            for i, r in enumerate(runs):
                x = x0 + i * (CW + GAP)
                if p := r.picture(t):
                    im.paste(p, (x, TOP))
                if b := r.before:
                    d.text((x, BARS), f"First time: {b.seconds:.0f} s, {len(b.calls)} calls", font=F["goal"], fill=DIM)
                    d.rectangle((x, BARS + 42, x + CW - 1, BARS + 60), fill=(70, 73, 78))
                    d.text((x, BARS + 82), f"Now: {min(t, r.seconds):.0f} s", font=F["goal"], fill=OK if t >= r.seconds else ACC)
                    d.rectangle((x, BARS + 124, x + CW - 1, BARS + 142), fill=(26, 28, 31))
                    d.rectangle((x, BARS + 124, x + max(1, int(CW * min(1, min(t, r.seconds) / b.seconds))), BARS + 142), fill=OK if t >= r.seconds else ACC)
                y = TOP + CH + 22
                past = [s for at, s in r.calls if at <= t]
                if t >= r.seconds:
                    d.rectangle((x - 5, TOP - 5, x + CW + 4, TOP + CH + 4), outline=OK, width=5)
                    d.text((x, y), f"{r.seconds:.0f} s, {len(r.calls)} call{'s' * (len(r.calls) != 1)}", font=F["done"], fill=OK)
                    for k, ln in enumerate(wrap(d, r.spec["result"], F["goal"], CW, 3)):
                        d.text((x, y + 46 + 34 * k), ln, font=F["goal"], fill=FG)
                    continue
                for s in past[-3:]:
                    new = s is past[-1]
                    for ln in wrap(d, s, F["stepb" if new else "step"], CW, 4 if new else 2):
                        d.text((x, y), ln, font=F["stepb" if new else "step"], fill=ACC if new else DIM)
                        y += 30
                    y += 12
            self.add(im)
            n += 1

    def clip(self, scene: dict) -> None:
        w, h, start = 1280, 800, float(scene.get("from", 0))
        dec, n, frame = play(scene["clip"], w, h, start=start), 0, None
        base = Image.new("RGB", (W, H), BG)
        d = ImageDraw.Draw(base)
        d.text((36, 40), scene["head"], font=F["head"], fill=FG)
        d.text((36, 112), "real time", font=F["small"], fill=ACC)
        y = 220
        for k, s in enumerate(scene["lines"]):
            for ln in wrap(d, s, F["done" if k == 0 else "goal"], W - w - 100, 5):
                d.text((w + 66, y), ln, font=F["done" if k == 0 else "goal"], fill=FG if k == 0 else DIM)
                y += 42 if k == 0 else 34
            y += 26
        while start + n / FPS < float(scene.get("until", 1e9)):
            raw = dec.stdout.read(w * h * 3)
            if len(raw) < w * h * 3:
                break
            frame = base.copy()
            frame.paste(Image.frombytes("RGB", (w, h), raw), (36, 200))
            self.add(frame)
            n += 1
        dec.kill()
        if frame:
            self.add(frame, FPS)


def main() -> None:
    spec = json.loads(Path(sys.argv[1]).read_text())
    film = Film(sys.argv[2])
    film.card([(spec["title"], "title", FG), *((t, "sub", DIM) for t in spec["sub"].split("\n"))], 2.6)
    for scene in spec["scenes"]:
        (film.runs if "runs" in scene else film.clip)(scene)
    film.card([(t, "title" if i == 0 else "end", FG if i == 0 else DIM) for i, t in enumerate(spec["end"])], 3.6)
    film.enc.stdin.close()
    film.enc.wait()


if __name__ == "__main__":
    main()
