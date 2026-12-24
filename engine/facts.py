"""One line about a file an app has just written, so that nobody has to open it in a second app to check it."""

from __future__ import annotations

import re
import struct
import wave
from pathlib import Path


def about(p: Path) -> str:
    """Such as "PNG 640x360". Empty for anything unknown or broken: this is a courtesy, never a reason to fail."""
    try:
        with open(p, "rb") as f:
            head = f.read(4096)
            kind = p.suffix.lower()
            if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
                return _wav(p)
            if kind == ".stl":
                return _stl(p, head)
            if head[:5] == b"%PDF-":
                return "PDF"
            if head[:8] == b"\x89PNG\r\n\x1a\n" or head[:3] == b"\xff\xd8\xff" or kind in (".webp", ".gif", ".bmp", ".tif", ".tiff"):
                from PIL import Image

                with Image.open(p) as im:  # reads the header only
                    return f"{im.format} {im.width}x{im.height}"
            if kind in (".csv", ".txt", ".json", ".md", ".svg", ".gcode", ".obj") and p.stat().st_size < 20_000_000:
                f.seek(0)
                return f"{sum(1 for _ in f)} lines"
    except (OSError, ValueError, EOFError, SyntaxError, struct.error, wave.Error, ImportError):
        pass
    return ""


def _wav(p: Path) -> str:
    with wave.open(str(p)) as w:
        return f"WAV {w.getnframes() / w.getframerate():.2f} s, {w.getframerate()} Hz, {w.getnchannels()} channel{'s' * (w.getnchannels() > 1)}"


def _stl(p: Path, head: bytes) -> str:
    import numpy as np

    size = p.stat().st_size
    if size > 200_000_000:
        return ""
    n = struct.unpack_from("<I", head, 80)[0] if size >= 84 else 0
    if size == 84 + 50 * n:
        pts = np.fromfile(p, np.dtype([("n", "<f4", 3), ("v", "<f4", (3, 3)), ("a", "<u2")]), n, offset=84)["v"].reshape(-1, 3)
    else:
        pts = np.array(re.findall(rb"vertex\s+(\S+)\s+(\S+)\s+(\S+)", p.read_bytes()), dtype="S24").astype(float).reshape(-1, 3)
        n = len(pts) // 3
    if not n:
        return "STL without triangles"
    return "STL " + " x ".join(f"{v:.4g}" for v in pts.max(0) - pts.min(0)) + f", {n} triangles"
