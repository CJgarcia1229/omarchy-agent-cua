"""Desk unit tests: no compositor, no apps. Real screens are covered by tests/desk_live.py."""

from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np

from engine import desk as D
from engine import desk_mcp, sight, wl


def frame(arr):
    return wl.Frame(arr.shape[1], arr.shape[0], arr.tobytes(), time.monotonic())


def words(*items):
    return [{"t": t, "x": x, "y": y, "w": len(t) * 8, "h": 14, "c": 90} for t, x, y in items]


class Isolation(unittest.TestCase):
    """The client must be unable to reach the user's own compositor."""

    def test_refuses_user_runtime_dir(self):
        rt = f"/run/user/{os.getuid()}"
        for root in (rt, "/", "/tmp/c1000/x"):
            with self.assertRaises(wl.WaylandError):
                wl.WaylandDesk(f"{rt}/wayland-1", allowed_root=root)

    def test_refuses_symlink_out_of_the_sandbox(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            s = socket.socket(socket.AF_UNIX)
            s.bind(f"{b}/real")
            os.symlink(f"{b}/real", f"{a}/wayland-1")
            with self.assertRaises(wl.WaylandError):
                wl.WaylandDesk(f"{a}/wayland-1", allowed_root=a)
            s.close()


class Steps(unittest.TestCase):
    def bad(self, steps, frag):
        with self.assertRaises(ValueError) as e:
            D.check_steps(steps)
        self.assertIn(frag, str(e.exception))

    def test_valid(self):
        D.check_steps([{"click": "File"}, {"click": [1, 2], "button": "right", "mods": ["ctrl"]}, {"type": "x", "at": "Name", "clear": True, "enter": True}, {"key": "ctrl+s"},
                       {"scroll": [5, 5], "dy": -3}, {"drag": [[0, 0], [9, 9]]}, {"wait": 100}, {"wait": "Done", "timeout": 60}, {"wait_file": "/tmp/x"}])

    def test_rejects(self):
        self.bad([], "non-empty")
        self.bad([{"clik": "File"}], "exactly one of")
        self.bad([{"click": "A", "type": "b"}], "exactly one of")
        self.bad([{"click": [1]}], "target must be")
        self.bad([{"click": "A", "buton": "right"}], "unknown option buton")
        self.bad([{"scroll": [1, 1]}], "needs dy or dx")
        self.bad([{"click": "ok"}, {"drag": [[1, 1]]}], "step 2")
        self.bad([{"wait": True}], "milliseconds or the text")

    def test_nothing_runs_when_a_later_step_is_invalid(self):
        d = object.__new__(D.Desk)
        d.wl = mock.Mock()
        with self.assertRaises(ValueError):
            d.do([{"click": [1, 1]}, {"nope": 1}])
        d.wl.click.assert_not_called()


class Finding(unittest.TestCase):
    def test_whole_phrase_beats_part_of_longer_one(self):
        h = sight.find(words(("Save", 10, 10), ("As...", 45, 10), ("Save", 10, 60)), "Save")
        self.assertEqual((h[0]["y"], len(h)), (67, 2))
        self.assertGreater(h[0]["score"], h[1]["score"])

    def test_ocr_confusions_and_ellipsis(self):
        self.assertTrue(sight.find(words(("Fi1e", 0, 0)), "File"))
        self.assertTrue(sight.find(words(("Export...", 0, 0)), "Export"))
        self.assertTrue(sight.find(words(("Export", 0, 0)), "Export…"))

    def test_short_targets_never_match_fuzzily(self):
        self.assertFalse(sight.find(words(("OR", 0, 0)), "OK"))
        self.assertFalse(sight.find(words(("Cat", 0, 0)), "Cut"))

    def test_icon_scraps_do_not_spoil_an_exact_match(self):
        h = sight.find(words(("Wy", 0, 0), ("Cylinder", 20, 0)), "Cylinder")
        self.assertGreaterEqual(h[0]["score"], 0.95)
        h = sight.find(words(("Save", 0, 0), ("As", 40, 0)), "Save")
        self.assertLess(h[0]["score"], 0.95)

    def test_opposites_do_not_match(self):
        self.assertFalse(sight.find(words(("Enable", 0, 0)), "Delete"))
        self.assertFalse(sight.find(words(("Discard", 0, 0)), "Save changes"))

    def pick(self, ws, target, recent=None, **step):
        d = object.__new__(D.Desk)
        d._recent = recent
        return d._pick(sight.find(ws, target), {**step, "_t": target})

    def test_ambiguity_stops_instead_of_guessing(self):
        ws = words(("OK", 10, 10), ("OK", 300, 200))
        with self.assertRaises(D.StepError) as e:
            self.pick(ws, "OK")
        self.assertIn("appears 2 times", str(e.exception))
        self.assertEqual(self.pick(ws, "OK", near=[290, 190])["y"], 207)
        self.assertEqual(self.pick(ws, "OK", nth=1)["y"], 17)
        self.assertIsNone(self.pick(ws, "OK", nth=5))

    def test_ambiguity_prefers_what_the_last_action_opened(self):
        ws = words(("Export", 10, 10), ("Export", 300, 200))
        t = np.zeros((50, 80), bool)
        t[12:14, 18:24] = True
        self.assertEqual(self.pick(ws, "Export", recent=t)["y"], 207)


class Seeing(unittest.TestCase):
    def screen(self, bg=30, fg=220, text="Continue", at=(100, 60)):
        from PIL import Image, ImageDraw, ImageFont

        im = Image.new("RGB", (480, 200), (bg,) * 3)
        ImageDraw.Draw(im).text(at, text, fill=(fg,) * 3, font=ImageFont.load_default(16))
        a = np.asarray(im)[..., ::-1]
        return np.dstack([a, np.zeros(a.shape[:2], np.uint8)]).copy()

    def test_reads_light_dark_and_low_contrast(self):
        for bg, fg in ((30, 220), (240, 20), (84, 200)):
            hits = sight.find(sight.Reader().words(self.screen(bg, fg)), "Continue")
            self.assertTrue(hits, (bg, fg))
            self.assertLess(abs(hits[0]["y"] - 70), 8)

    def test_second_read_only_reads_new_lines(self):
        r = sight.Reader()
        a = self.screen()
        r.words(a)
        with mock.patch.object(sight, "_read_box", side_effect=AssertionError("read again")):
            r.words(a.copy())
            moved = np.roll(a, 48, axis=0)  # scrolled: same line, new place
            self.assertTrue(sight.find(r.words(moved), "Continue"))

    def test_changed_tiles(self):
        a = self.screen()
        b = a.copy()
        self.assertFalse(sight.changed_tiles(a, b).any())
        b[100, 200] = 255
        self.assertEqual(int(sight.changed_tiles(a, b).sum()), 1)
        self.assertEqual(sight.tiles_bbox(sight.changed_tiles(a, b), 480, 200), (192, 96, 16, 16))


class Settling(unittest.TestCase):
    def desk(self, frames):
        d = object.__new__(D.Desk)
        it = iter(frames)
        last = [None]

        def cap():
            last[0] = next(it, last[0])
            return last[0]

        d.wl = mock.Mock(capture=cap)
        d.last = d._recent = None
        return d

    def f(self, v):
        a = np.zeros((160, 160, 4), np.uint8)
        a[:80, :80] = v
        return frame(a)

    def test_waits_for_the_change_to_finish(self):
        a, b, c = self.f(0), self.f(100), self.f(200)
        d = self.desk([a, a, b, b, c])
        got, moving = d.settle(a, react=0.5, quiet=0.05, cap=2)
        self.assertEqual((got.data, moving), (c.data, False))

    def test_no_reaction_returns_quickly(self):
        a = self.f(0)
        t = time.monotonic()
        self.desk([a]).settle(a, react=0.1)
        self.assertLess(time.monotonic() - t, 0.4)

    def test_endless_animation_is_capped_and_reported(self):
        d = self.desk([self.f(i % 250 * 1) for i in range(0, 25000, 20)])
        t = time.monotonic()
        _, _m = d.settle(self.f(0), quiet=0.05, cap=0.6)
        self.assertLess(time.monotonic() - t, 1.2)


class Waiting(Settling):
    def test_long_wait_ends_once_the_app_is_idle(self):
        a = self.f(0)
        d = self.desk([a])
        d.last, d.busy = a, lambda: False
        t = time.monotonic()
        self.assertIn("app idle", d._pause(20))
        self.assertLess(time.monotonic() - t, 4)

    def test_long_wait_is_kept_while_the_app_works(self):
        a = self.f(0)
        d = self.desk([a])
        d.last, d.busy = a, lambda: True
        t = time.monotonic()
        self.assertEqual(d._pause(2.5), "")
        self.assertGreater(time.monotonic() - t, 2.3)

    def test_missing_text_fails_early_only_without_an_explicit_timeout(self):
        for step, lo, hi in (({}, 1.4, 3.5), ({"timeout": 4}, 3.9, 5.5)):
            a = self.f(0)
            d = self.desk([a])
            d.last, d.busy, d._hits, d._fit = a, lambda: False, lambda t: [], lambda: None
            t = time.monotonic()
            with self.assertRaises(D.StepError):
                d.locate("Nope", step, 5.0 if not step else 4.0)
            self.assertTrue(lo < time.monotonic() - t < hi, (step, time.monotonic() - t))


class Keyboard(unittest.TestCase):
    def kb(self):
        k = object.__new__(wl.WaylandDesk)
        k._lock = threading.RLock()
        k._kbd, k._extra, k.sent = 9, {}, []
        k._send = lambda o, op, body=b"", fd=None: k.sent.append((op, body))
        k._roundtrip = lambda: None
        k._base_keymap = wl.us_keymap()
        return k

    def codes(self, k):
        import struct

        return [struct.unpack("<III", b)[1:] for op, b in k.sent if op == 1]

    def test_chord_order(self):
        k = self.kb()
        k.key("ctrl+shift+s", hold=0)
        self.assertEqual(self.codes(k), [(29, 1), (42, 1), (31, 1), (31, 0), (42, 0), (29, 0)])

    def test_plus_and_unknown(self):
        k = self.kb()
        k.key("ctrl++", hold=0)
        self.assertIn((13, 1), self.codes(k))
        for bad in ("hyper+x", "ctrl+nope"):
            with self.assertRaises(ValueError):
                k.key(bad)

    def test_nothing_stays_held(self):
        k = self.kb()
        k.type("Hi THERE é✓ ok", delay=0)
        held = {}
        for c, s in self.codes(k):
            held[c] = s
        self.assertFalse([c for c, s in held.items() if s])

    def test_unicode_keymap_compiles(self):
        import ctypes

        k = self.kb()
        blobs = []
        with mock.patch.object(os, "write", side_effect=lambda fd, b: blobs.append(b) or len(b)):
            k.type("é✓漢", delay=0)
        lib = ctypes.CDLL("libxkbcommon.so.0")
        lib.xkb_context_new.restype = ctypes.c_void_p
        lib.xkb_keymap_new_from_string.restype = ctypes.c_void_p
        lib.xkb_keymap_new_from_string.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int, ctypes.c_int]
        self.assertTrue(lib.xkb_keymap_new_from_string(lib.xkb_context_new(0), blobs[-1].rstrip(b"\0"), 1, 0))


class Mcp(unittest.TestCase):
    def test_small_surface(self):
        self.assertEqual([t["name"] for t in desk_mcp.TOOLS], ["desk_open", "desk_do", "desk_see", "desk_close"])
        self.assertLess(len(json.dumps(desk_mcp.TOOLS)) + len(desk_mcp.INSTRUCTIONS), 7000)

    def test_unopened_desk_says_what_to_do(self):
        s = desk_mcp.Server()
        out = []
        s.send = out.append
        s._call(1, {"name": "desk_do", "arguments": {"steps": [{"click": "x"}]}})
        self.assertTrue(out[0]["result"]["isError"])
        self.assertIn("desk_open", out[0]["result"]["content"][0]["text"])

    def test_docs_mention_every_verb(self):
        doc = desk_mcp.TOOLS[1]["description"]
        for v in D.VERBS:
            self.assertIn(f'"{v}"', doc)

    def test_browser_never_uses_the_users_profile(self):
        d = object.__new__(D.Desk)
        with tempfile.TemporaryDirectory() as t:
            d.rt, d.home = Path(t), Path.home()
            d.profile = "mine"
            cmd = d._browser_cmd(["chromium", "--user-data-dir=/srv/x/chromium", "https://a"])
            dirs = [c for c in cmd if c.startswith("--user-data-dir")]
            self.assertEqual(dirs, ["--user-data-dir=" + str(d.rt / "home" / "browser")])


if __name__ == "__main__":
    unittest.main()
