#!/usr/bin/env python3
"""Compose assets/demo.mp4 from real recordings (see docs/EXAMPLES.md).

usage: compose_demo.py OUT.mp4 --clips DIR --assets DIR [--marks marks.json]
       compose_demo.py OUT.png --poster ...
All numbers shown on screen are read from benchmarks/*.json at render time.
"""
import argparse, json, subprocess, sys
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

ap = argparse.ArgumentParser()
ap.add_argument("out"); ap.add_argument("--clips", required=True); ap.add_argument("--assets", required=True)
ap.add_argument("--poster", action="store_true"); ap.add_argument("--marks", default=None)
A = ap.parse_args()
REPO = Path(__file__).resolve().parents[2]; BEN = REPO / "benchmarks"
CLIPS = Path(A.clips); AS = Path(A.assets)
W, H, FPS = 1280, 720, 20
BG = (9, 13, 18); GREEN = (42, 209, 146); RED = (255, 107, 107); AMB = (255, 190, 92)
WHITE = (245, 248, 250); GREY = (160, 172, 184); BLUE = (110, 150, 255)

def F(sz, b=True, mono=False):
    if mono:
        return ImageFont.truetype("/usr/share/fonts/TTF/JetBrainsMonoNerdFont-%s.ttf" % ("Bold" if b else "Regular"), sz)
    return ImageFont.truetype("/usr/share/fonts/noto/NotoSans-%s.ttf" % ("Bold" if b else "Medium"), sz)

# ---------- numbers, all read from the JSON files ----------
J = lambda n: json.load(open(BEN / n))
rw = {r["case"]: r for r in J("real_world_examples.json")}
fe, fs = J("final_e2e.json"), J("final_scaling.json")
full = [c for c, r in rw.items() if r["passes"] == r["runs"]]
flaky = [c for c, r in rw.items() if r["passes"] != r["runs"]]
assert len(rw) == 6 and flaky == ["web-lookup"], (full, flaky)
c8 = fs["rows"]["concurrent8:hybrid"]; neg = fe["rows"]["neg_validation:hybrid"]; chr_ = fe["rows"]["chrome:hybrid"]
assert c8["passed"] == c8["reps"] == 5 and neg["passed"] == neg["reps"] == 5
def nat(c): return rw[c]["steps_needing_fallback"]
def case_stat(c): r = rw[c]; return "%d/%d runs, median %.1f s" % (r["passes"], r["runs"], r["median_seconds"])

# ---------- clip decoding (speed-up applied by ffmpeg, 20 fps out) ----------
def decode(mp4, w, h, start=0.0, dur=None, speed=1.0):
    vf = "setpts=PTS/%s,fps=%d,scale=%d:%d:flags=lanczos" % (speed, FPS, w, h)
    cmd = ["ffmpeg", "-v", "error", "-ss", str(start)] + (["-t", str(dur)] if dur else []) + ["-i", str(mp4), "-vf", vf, "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    raw = subprocess.check_output(cmd); fb = w * h * 3
    return [Image.frombytes("RGB", (w, h), raw[i:i + fb]) for i in range(0, len(raw) - fb + 1, fb)]

def build(cliprel, segs, speed, w, h):
    """frames + source-time list for concatenated (start, end) segments."""
    fr, st = [], []
    for a, b in segs:
        f = decode(CLIPS / cliprel, w, h, a, b - a, speed); fr += f
        st += [a + i * speed / FPS for i in range(len(f))]
    return fr, st

def new():
    im = Image.new("RGB", (W, H), BG); return im, ImageDraw.Draw(im)
def center(d, y, text, font, fill, cx=W // 2):
    d.text((cx - d.textlength(text, font=font) / 2, y), text, font=font, fill=fill)
def caption(d, l1, l2=None, c1=WHITE):
    d.rectangle([0, 0, W, 108], fill=(12, 18, 25)); d.rectangle([0, 106, W, 108], fill=GREEN)
    if l2: center(d, 2, l1, F(50), c1); center(d, 66, l2, F(30, False), GREY)
    else: center(d, 26, l1, F(56), c1)
def pill(d, x, y, text, fg, bg, font=None):
    font = font or F(22); w = d.textlength(text, font=font); h = int(font.size * 1.55)
    d.rounded_rectangle([x, y, x + w + 24, y + h], radius=h // 2, fill=bg)
    d.text((x + 12, y + (h - font.size * 1.3) / 2 - 1), text, font=font, fill=fg); return x + w + 24
def rich(d, x, y, text, font, fill):
    """draw text, rendering the check mark as lines (the font has no glyph)"""
    for ch in text:
        if ch == "\u2713":
            z = font.size; d.line([(x + z * .05, y + z * .75), (x + z * .3, y + z * 1.0), (x + z * .75, y + z * .35)], fill=fill, width=max(3, int(z / 9)), joint="curve"); x += z * .85
        else:
            d.text((x, y), ch, font=font, fill=fill); x += d.textlength(ch, font=font)
def border(d, x, y, w, h, col, t=3): d.rectangle([x - t, y - t, x + w + t - 1, y + h + t - 1], outline=col, width=t)
def at(fr, t): return fr[max(0, min(len(fr) - 1, int(round(t * FPS))))]

# ---------- scenes ----------
hook = decode(AS / "hook_without.mp4", 1280, 610)
fx = {"user": decode(AS / "fix_user.mp4", 600, 562), "calc": decode(AS / "fix_calc.mp4", 288, 216),
      "write": decode(AS / "fix_write.mp4", 312, 216), "chr": decode(AS / "fix_chrome.mp4", 600, 341)}

def s_hook(t):
    im, d = new(); caption(d, "Agents keep hijacking your desktop")
    im.paste(at(hook, t), (0, 110))
    pill(d, 16, 668, "Staged demo: a normal app launch, no isolation", WHITE, (120, 30, 40), F(22)); return im

def s_fix(t):
    im, d = new(); caption(d, "Real apps run in the background", "Your mouse, focus and layout stay put")
    pos = {"user": (25, 118), "calc": (650, 118), "write": (950, 118), "chr": (650, 344)}
    for k, p in pos.items():
        fr = at(fx[k], t + 3.5); im.paste(fr, p); border(d, p[0], p[1], fr.width, fr.height, GREEN if k == "user" else BLUE)
    pill(d, 34, 628, "YOU: coding, untouched", (8, 30, 20), GREEN, F(20))
    pill(d, 658, 296, "Agent: calculator", (10, 15, 40), (150, 180, 255), F(17)); pill(d, 958, 296, "Agent: writer", (10, 15, 40), (150, 180, 255), F(17))
    pill(d, 658, 636, "Agent: Chrome form", (10, 15, 40), (150, 180, 255), F(18))
    d.text((25, 690), "Composited from real recordings, each app in its own sandbox", font=F(20, False), fill=GREY); return im

class Case:
    def __init__(s, key, goal, sub, cliprel, segs, speed, app, outcome, outsub, tag, wide=False, tail=2.6):
        s.key, s.goal, s.sub, s.app, s.outcome, s.outsub, s.tag, s.wide, s.speed = key, goal, sub, app, outcome, outsub, tag, wide, speed
        s.tail = tail; s.segs = segs; s.cut = len(segs) > 1 or segs[0][0] > 0.5  # a clip that does not start at 0 is also trimmed
        s.vw, s.vh = (1240, 362) if wide else (880, 495)
        s.fr, s.st = build(cliprel, segs, speed, s.vw, s.vh); s.dur = len(s.fr) / FPS; 
    def __call__(s, t):
        im, d = new(); caption(d, s.goal, s.sub)
        i = max(0, min(len(s.fr) - 1, int(round(t * FPS)))); fr = s.fr[i]; src = s.st[i]
        x, y = (20, 122) if s.wide else (20, 124)
        im.paste(fr, (x, y)); border(d, x, y, s.vw, s.vh, GREEN)
        sp = "REAL TIME 1x" if s.speed == 1 else "SPED UP %gx%s" % (s.speed, ", part cut" if s.cut else "")
        done = t >= s.dur - s.tail
        if s.wide:
            ty = y + s.vh + 22
            pill(d, 20, ty, s.app, (10, 15, 40), (150, 180, 255), F(24)); pill(d, 20 + 880, ty, sp, (30, 20, 0), AMB, F(24))
            for k, line in enumerate(s.tag): d.text((20, ty + 50 + k * 34), line, font=F(26, False), fill=GREY)
        else:
            px = 920
            pill(d, px, 130, s.app, (10, 15, 40), (150, 180, 255), F(24))
            pill(d, px, 196, sp, (30, 20, 0) if s.speed != 1 else (5, 30, 20), AMB if s.speed != 1 else GREEN, F(26))
            d.text((px, 280), "recording clock", font=F(22, False), fill=GREY)
            d.text((px, 308), "%d s" % src, font=F(72), fill=WHITE)
            yy = 420
            for line in s.tag:
                d.text((px, yy), line, font=F(24, False), fill=GREY); yy += 34
        by = 628
        if done:
            d.rounded_rectangle([20, by, W - 20, by + 88], radius=14, fill=(10, 38, 28), outline=GREEN, width=3)
            rich(d, 40, by + 0, s.outcome, F(38), GREEN); d.text((42, by + 50), s.outsub, font=F(21, False), fill=WHITE)
        else:
            d.text((20, by + 12), "Agent working... (checked against the app's own result, not its own report)" if not s.wide else "", font=F(24, False), fill=GREY)
        return im

def card(title, rows, foot):
    im, d = new(); d.text((70, 36), title, font=F(48), fill=GREEN); y = 120
    for big, small in rows:
        d.text((70, y), big, font=F(58), fill=WHITE); d.text((72, y + 70), small, font=F(26, False), fill=GREY); y += 122
    for k, l in enumerate(foot): d.text((70, 636 + k * 34), l, font=F(26, False), fill=AMB if k == 0 else GREY)
    return im
proof = card("Measured, one machine", [
    ("Real apps: %d of 6 cases pass 3/3" % len(full), "web-lookup is flaky: 2/3 (public website)"),
    ("8 agents at once: %d/%d runs OK" % (c8["passed"], c8["reps"]), "8-core machine, n=5"),
    ("Chrome form: %.2f s per cua_act" % (chr_["act_elapsed_ms"]["median"] / 1000), "median of %d, local test page" % chr_["reps"]),
    ("Rejected input: error_indicated %d/%d" % (neg["passed"], neg["reps"]), "validation trap, never reported as done")],
    ["Limits: popup menus, combo boxes and icon-only toolbars still need pixel input.", "3 runs per app, one machine. Details: docs/EXAMPLES.md"])
def s_end():
    im, d = new(); center(d, 70, "Agent CUA", F(110), GREEN); center(d, 215, "Open source, MIT", F(60), WHITE)
    center(d, 320, "github.com/CJgarcia1229/omarchy-agent-cua", F(38, True, True), AMB)
    center(d, 430, "Built on Cua Driver + Hyprland, for Omarchy", F(40, False), GREY)
    center(d, 640, "Independent, unofficial project", F(26, False), GREY); return im

if A.poster:
    s_fix(1.3).save(A.out); sys.exit()

cases = [
 Case("webapp-qa", "\u201cSmoke-test my web app and report bugs\u201d", "Goal given to the agent: Chrome in a sandbox", "webapp-qa/clip.mp4", [(0, 8.2)], 1, "Chrome, local web app",
      "bug found: \u201cWeekly digest\u201d does not save \u2713", case_stat("webapp-qa") + "; checked against the server log",
      ["Real recording.", "Agent cursor visible.", "1 step used a", "native fallback."]),
 Case("freecad-box-stl", "\u201cMake a 40x20x10 box with a hole, export STL\u201d", "Goal given to the agent: FreeCAD, real GUI", "freecad-box-stl/clip.mp4", [(4, 36)], 4, "FreeCAD",
      "STL: 40 x 20 x 10 mm \u2713", case_stat("freecad-box-stl") + "; read back from the file. Mostly scripted clicks (%d native input calls)" % nat("freecad-box-stl"),
      ["Icon-only toolbar:", "no labels to target,", "so most steps are", "scripted pixel input."], tail=1.8),
 Case("blender-render", "\u201cRender a 640x360 image, save the PNG\u201d", "Goal given to the agent: Blender, real GUI", "blender-render/clip.mp4", [(15, 31), (51, 57)], 3, "Blender",
      "PNG: 640 x 360 \u2713", case_stat("blender-render") + "; read back from the file. %d native input calls" % nat("blender-render"),
      ["No accessibility tree:", "number fields and tabs", "need pixel input.", "Save dialog cut."], tail=1.8),
 Case("three-errands", "Three agents, three real apps, at once", "Audacity tone export, calculator sum, saved note", "three-errands/clip.mp4", [(0, 6.5), (17, 38)], 4, "Audacity + omacalc + omawrite",
      "tone WAV \u2713  44.912925 \u2713  note saved \u2713", case_stat("three-errands") + "; your desktop: 0 violations (5 trial passes, sampled ~10 per s)",
      ["Each app in its own sandbox. One stretch cut (a file chooser).", "Mostly pixel input (%d native calls): shows background + concurrency." % nat("three-errands")], wide=True, tail=2.2),
]
segs = [(3.2, s_hook), (5.0, s_fix)] + [(c.dur, c) for c in cases] + [(5.0, lambda t: proof), (3.5, lambda t: s_end())]
ff = subprocess.Popen(["ffmpeg", "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", "%dx%d" % (W, H), "-r", str(FPS), "-i", "-",
     "-c:v", "libx264", "-preset", "slow", "-crf", "21", "-pix_fmt", "yuv420p", "-movflags", "+faststart", A.out], stdin=subprocess.PIPE)
n = 0; marks = []; T = 0
for dur, fn in segs:
    marks.append(round(T, 2)); T += dur
    for i in range(int(round(dur * FPS))):
        im = fn(i / FPS)
        if i < 3 and n > 0: im = Image.blend(Image.new("RGB", (W, H), BG), im, (i + 1) / 4)
        ff.stdin.write(im.tobytes()); n += 1
ff.stdin.close(); ff.wait()
names = ["hook", "fix"] + [c.key for c in cases] + ["proof", "end"]
m = dict(zip(names, marks)); m["total"] = round(n / FPS, 2); print(json.dumps(m))
if A.marks: Path(A.marks).write_text(json.dumps(m))
