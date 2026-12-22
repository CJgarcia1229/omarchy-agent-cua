"""Plain-language desktop tasks with an independent check. The agent sees only `goal`; `{out}` is an empty folder."""

from __future__ import annotations

import re
import struct
import wave
from pathlib import Path


def _stl(p: Path):
    b = p.read_bytes()
    pts = []
    if b[:5] == b"solid" and b"facet" in b[:400]:
        v = [tuple(map(float, m)) for m in re.findall(rb"vertex\s+(\S+)\s+(\S+)\s+(\S+)", b)]
        pts = [v[i:i + 3] for i in range(0, len(v), 3)]
    else:
        n = struct.unpack_from("<I", b, 80)[0]
        for i in range(n):
            f = struct.unpack_from("<12f", b, 84 + 50 * i)
            pts.append([f[3:6], f[6:9], f[9:12]])
    vs = [v for t in pts for v in t]
    size = sorted(round(max(v[k] for v in vs) - min(v[k] for v in vs), 2) for k in range(3))
    vol = sum((a[0] * (b[1] * c[2] - b[2] * c[1]) - a[1] * (b[0] * c[2] - b[2] * c[0]) + a[2] * (b[0] * c[1] - b[1] * c[0])) / 6 for a, b, c in pts)
    return size, abs(vol)


def freecad(out: Path, _say: str):
    size, vol = _stl(out / "bracket.stl")
    return size == [10, 20, 40] and abs(vol - (8000 - 3.14159 * 9 * 10)) < 15, f"size {size}, volume {vol:.0f} (want 7717)"


def blender(out: Path, _say: str):
    from PIL import Image

    im = Image.open(out / "frame.png")
    return im.size == (640, 360) and len(im.convert("RGB").getcolors(1 << 20) or []) > 20, f"{im.format} {im.size}"


def audacity(out: Path, _say: str):
    import numpy as np

    with wave.open(str(out / "tone.wav")) as w:
        n, r, ch = w.getnframes(), w.getframerate(), w.getnchannels()
        raw = np.frombuffer(w.readframes(n), {2: np.int16, 4: np.int32}.get(w.getsampwidth(), np.int16))[::ch].astype(float)
    hz = float(np.argmax(np.abs(np.fft.rfft(raw * np.hanning(len(raw))))) * r / len(raw))
    return abs(n / r - 3) < 0.05 and abs(hz - 440) < 2, f"{n / r:.2f}s at {hz:.0f} Hz"


def web(out: Path, say: str):
    return "weekly digest" in say.lower(), say.strip()[-160:]


GUI = " Work in the app's own window with mouse and keyboard, the way a person would: no scripting console, no macros and no command-line options that do the work."

TASKS = {
    "freecad": {"needs": "freecad", "check": freecad, "goal": "Using the FreeCAD app, model a 40 x 20 x 10 mm box with a 6 mm diameter hole through the centre of its 40x20 face, and export it as {out}/bracket.stl." + GUI},
    "blender": {"needs": "blender", "check": blender, "goal": "Using the Blender app, render the default scene at 640x360 and save the image as {out}/frame.png." + GUI},
    "audacity": {"needs": "audacity", "check": audacity, "goal": "Using the Audacity app, generate a 3 second 440 Hz sine tone and export it as {out}/tone.wav." + GUI},
    "webqa": {"needs": "google-chrome-stable", "check": web, "server": "examples/webapp-qa/app", "goal": "Smoke-test the web app at {url} in a browser: sign up, change every setting and save, reload and check it all stuck, add and delete a list item. Exactly one thing is broken. End your answer by naming it."},
}
