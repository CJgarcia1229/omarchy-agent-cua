"""Desk unit tests: no compositor, no apps. Real screens are covered by tests/desk_live.py."""

from __future__ import annotations

import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

os.environ.setdefault("OMP_THREAD_LIMIT", "1")  # before NumPy loads OpenMP, as the server does
import numpy as np

from engine import desk as D
from engine import desk_mcp, screens, sight, wl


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
                wl.WaylandDesk(f"{rt}/wayland-1", allowed_root=root, ns=1)

    def test_refuses_symlink_out_of_the_sandbox(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            s = socket.socket(socket.AF_UNIX)
            s.bind(f"{b}/real")
            os.symlink(f"{b}/real", f"{a}/wayland-1")
            with self.assertRaises(wl.WaylandError):
                wl.WaylandDesk(f"{a}/wayland-1", allowed_root=a, ns=1)
            s.close()

    def test_refuses_a_server_outside_the_desk(self):
        with tempfile.TemporaryDirectory() as a:
            s = socket.socket(socket.AF_UNIX)
            s.bind(f"{a}/wayland-1")
            s.listen(1)
            for ns in (0, 12345):
                with self.assertRaisesRegex(wl.WaylandError, "does not belong"):
                    wl.WaylandDesk(f"{a}/wayland-1", allowed_root=a, ns=ns)
                c, _ = s.accept()
                self.assertEqual(c.recv(64), b"")  # hung up without having sent anything
                c.close()
            s.close()

    def test_apps_get_named_variables_only(self):
        env = {"PATH": "/bin", "LC_TIME": "C", "DATABASE_URL": "x", "HTTPS_PROXY": "http://u:p@h", "SSH_AUTH_SOCK": "/s", "WAYLAND_DISPLAY": "wayland-1", "MY_KEY": "k", "EXTRA": "1", "AGENT_DESK_PASS_ENV": "EXTRA"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(set(screens.base_env()), {"PATH", "LC_TIME", "EXTRA"})

    def test_wall_hides_the_session_and_other_desks_but_not_its_own(self):
        with tempfile.TemporaryDirectory() as t:
            w = screens.app_wall(Path("/tmp/c1/abc"), hide=(Path("/etc"), Path.home(), Path("/")), cwd=t)
        hidden = [w[i + 1] for i, a in enumerate(w) if a == "--tmpfs"]
        self.assertIn("/etc", hidden)
        for d in ("/", "/tmp", str(Path.home()), str(Path.home().parent)):
            self.assertNotIn(d, hidden)
        own, shared = w.index("/tmp/c1/abc"), hidden.index("/tmp/c1/abc/host-tmp")
        self.assertEqual(shared, len(hidden) - 1 - (1 if screens.X11.is_dir() else 0))
        self.assertGreater(own, w.index("/tmp/c1/abc/host-tmp"))
        self.assertEqual(w[-2:], [t, "--"])

    def test_paths_of_ours_stay_reachable_from_inside(self):
        rt = Path("/tmp/c1/abc")
        self.assertEqual(screens.seen_inside("/tmp/venv/bin/python", rt), "/tmp/c1/abc/host-tmp/venv/bin/python")
        self.assertEqual(screens.seen_inside("/tmp/c1/abc/keeper.py", rt), "/tmp/c1/abc/keeper.py")
        self.assertEqual(screens.seen_inside("/usr/bin/sway", rt), "/usr/bin/sway")

    def test_owner_leaving_during_a_stalled_start_ends_the_keeper(self):
        from engine import keeper

        with tempfile.TemporaryDirectory() as t:
            t = Path(t)
            (t / "bin").mkdir()
            (t / "bin/bwrap").write_text("#!/bin/sh\nexec sleep 30\n")  # starts, says nothing, keeps every pipe open
            (t / "bin/bwrap").chmod(0o755)
            rt = t / "rt"
            rt.mkdir()
            (t / "spec.json").write_text(json.dumps({"id": "abc", "name": "x", "rt": str(rt), "meta": str(t / "m.json"), "env": {"PATH": f"{t}/bin:/usr/bin:/bin"}, "box": [], "inside": [], "commands": []}))
            with socket.socket(socket.AF_UNIX) as srv, open(t / "lock", "w+") as lock:
                srv.bind(str(rt / "owner.sock"))
                srv.listen(1)
                p = subprocess.Popen([sys.executable, keeper.__file__, "abc", str(t / "spec.json")])
                self.addCleanup(p.kill)
                line, _ = srv.accept()
                socket.send_fds(line, [b"lock"], [lock.fileno()])
                with self.assertRaises(subprocess.TimeoutExpired):
                    p.wait(0.3)
                line.close()
                self.assertEqual(p.wait(3), 0)
                self.assertFalse(rt.exists())

    def test_session_sockets_in_a_shared_folder_are_hidden_one_by_one(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as t, socket.socket(socket.AF_UNIX) as a:
            sock = Path(t) / "wayland-7"
            a.bind(str(sock))
            with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": "/tmp", "WAYLAND_DISPLAY": str(sock)}):
                args = screens._hidden()
            self.assertNotIn("/tmp", args)
            self.assertIn(["--ro-bind", "/dev/null", str(sock)], [args[i:i + 3] for i in range(len(args))])


class Wire(unittest.TestCase):
    """The Wayland stream itself, against a scripted other end."""

    def client(self):
        a, b = socket.socketpair()
        k = object.__new__(wl.WaylandDesk)
        k._lock, k._s, k._buf, k.broken = threading.RLock(), a, b"", False
        k._on, k._free, k._next, k._down, k._up, k._shm_cache = {1: k._display_event}, [], 2, [], [], None
        a.settimeout(0.3)
        self.addCleanup(b.close)
        self.addCleanup(a.close)
        return k, b

    def test_pointer_position_is_noted_for_viewers(self):
        k, _b = self.client()
        with tempfile.TemporaryDirectory() as t:
            f = Path(t) / "pointer"
            k.pos = (12, 34)
            k._note()  # nobody watches
            k.pointer_file = f
            k._note()
            self.assertRegex(f.read_text(), r"^\s*12\s+34\s+0\s+0\s+0\.000\n$")
            other = Path(t) / "mine"
            other.write_text("untouched")
            f.unlink()
            f.symlink_to(other)  # an app can write here too
            k._note()
            self.assertEqual(other.read_text(), "untouched")

    def test_viewer_draws_the_pointer_itself_and_survives_a_bad_file(self):
        from engine import desk_view as V

        with tempfile.TemporaryDirectory() as t:
            f, blank = Path(t) / "pointer", wl.Frame(100, 80, bytes([90]) * 32000, 0.0)
            d = mock.Mock(capture=lambda: blank, pointer_file=f)
            for text, drawn in ((None, False), ("junk", False), ("1 2 3\n", False), ("   20    30     0     0            0.000\n", True), ("99999 99999     0     0            0.000\n", False)):
                if text is not None:
                    f.write_text(text)
                self.assertEqual(V.picture(d).tobytes() != blank.data, drawn, text)

    def test_malformed_sizes_end_the_connection(self):
        for size in (0, 4, 10):
            k, b = self.client()
            b.sendall(struct.pack("<II", 5, size << 16) + b"\0" * 16)
            with self.assertRaisesRegex(wl.WaylandError, "malformed"):
                k._pump(1)
            self.assertTrue(k.broken)

    def test_fragments_and_several_messages_in_one_read(self):
        k, b = self.client()
        got = []
        i = k._new(lambda op, body: got.append((op, body)))
        m = b"".join(struct.pack("<III", i, 12 << 16 | n, n) for n in range(3))
        b.sendall(m[:15])
        k._pump(1)
        b.sendall(m[15:])
        k._pump(1)
        self.assertEqual(got, [(n, struct.pack("<I", n)) for n in range(3)])

    def test_numbers_are_reused_only_after_delete_id(self):
        k, b = self.client()
        i = k._new()
        self.assertNotEqual(k._new(), i)
        b.sendall(struct.pack("<III", 1, 12 << 16 | 1, i))
        k._pump(1)
        self.assertEqual(k._new(), i)

    def test_short_write_sends_the_rest_without_the_descriptor(self):
        k, b = self.client()
        real, fds = k._s, []

        class Slow:
            def sendmsg(self, bufs, anc):
                fds.append(anc)
                return real.sendmsg([bufs[0][:3]], anc)

            def __getattr__(self, n):
                return getattr(real, n)

        k._s = Slow()
        with tempfile.TemporaryFile() as f:
            k._send(7, 2, b"abcdefgh", fd=f.fileno())
        data, anc, *_ = b.recvmsg(64, 64)
        while len(data) < 16:
            data += b.recv(64)
        for _, _, raw in anc:
            os.close(struct.unpack("i", raw[:4])[0])
        self.assertEqual((data, len(fds)), (struct.pack("<II", 7, 16 << 16 | 2) + b"abcdefgh", 1))

    def test_failed_gesture_releases_everything_and_hangs_up(self):
        k, b = self.client()
        k._ptr, k._kbd, k.size, k.pos = 20, 21, (100, 100), (0, 0)
        with mock.patch.object(k, "move", side_effect=[None, wl.WaylandError("stuck")]):
            with self.assertRaises(wl.WaylandError):
                k.drag([(1, 1), (50, 50)], mods=("ctrl",))
        self.assertTrue(k.broken)
        data = b.recv(4096)
        held = {}
        while data:
            obj, so = struct.unpack_from("<II", data)
            if (obj, so & 0xFFFF) in ((20, 2), (21, 1)):
                _, code, down = struct.unpack_from("<III", data, 8)
                held[code] = down
            data = data[so >> 16:]
        self.assertEqual(held, {0x110: 0, 29: 0})

    def test_next_connection_lets_go_of_what_the_broken_one_held(self):
        old, _ = self.client()
        old._down = [("k", 42), ("b", 0x110)]
        k, b = self.client()
        k._ptr, k._kbd = 20, 21
        b.sendall(struct.pack("<III", 2, 12 << 16, 0))  # the compositor's answer
        k.take_over(old)
        data, sent = b.recv(4096), []
        while data:
            obj, so = struct.unpack_from("<II", data)
            sent.append((obj, so & 0xFFFF, *struct.unpack_from(f"<{((so >> 16) - 8) // 4}I", data, 8)))
            data = data[so >> 16:]
        self.assertEqual([(o, op, *rest[1:]) for o, op, *rest in sent[:2]], [(20, 2, 0x110, 0), (21, 1, 42, 0)])
        self.assertEqual(sent[2], (21, 2, 0, 0, 0, 0))
        self.assertEqual((k._down, k._up), ([], []))

    def test_a_release_counts_only_once_the_compositor_has_answered(self):
        k, _ = self.client()
        k._ptr, k._kbd, k.size, k.pos = 20, 21, (100, 100), (5, 5)
        with mock.patch.object(k, "_until", side_effect=wl.WaylandError("stuck")), self.assertRaises(wl.WaylandError):
            k.key("ctrl+s", hold=0)
        self.assertCountEqual(k._down, [("k", 29), ("k", 31)])
        k, b = self.client()
        k._ptr, k._kbd = 20, 21
        b.sendall(struct.pack("<III", 2, 12 << 16, 0))
        k.key("ctrl+s", hold=0)
        self.assertEqual((k._down, k._up), ([], []))

    def test_clipboard_is_whole_or_an_error(self):
        k, _ = self.client()
        k._clip, k._offers = 9, {9: ["text/plain"]}
        for text, finish in (("x" * 300_000 + "é", True), ("part", False)):
            keep = []

            def give(_obj, _op, _body, fd):
                w = os.dup(fd)

                def run():
                    raw = text.encode()
                    assert os.write(w, raw) == len(raw)  # one large write, the way toolkits do it
                    os.close(w) if finish else keep.append(w)

                threading.Thread(target=run, daemon=True).start()

            with mock.patch.object(k, "_send", side_effect=give), mock.patch.object(k, "_roundtrip"):
                if finish:
                    self.assertEqual(k.clipboard(), text)
                else:
                    with self.assertRaises(TimeoutError):
                        k.clipboard(timeout=0.2)
            for w in keep:
                os.close(w)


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
        self.bad([{"wait": True}], "milliseconds, or the text")
        self.bad([{"wait_file": "/x", "timeout": float("inf")}], "0 to 300")
        self.bad([{"wait_file": "/x", "timeout": float("nan")}], "0 to 300")
        self.bad([{"click": [float("nan"), 1]}], "target must be")
        self.bad([{"click": "ok"}, {"key": "ctrl+nope"}], "step 2: unknown key")
        self.bad([{"click": "a", "near": 5}], "target must be")
        self.bad([{"click": "a", "nth": 0}], "nth must be")
        self.bad([{"key": "a", "times": 5000}], "times must be")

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
        scrap = words(("Wy", 0, 0), ("Cylinder", 20, 0))
        scrap[0]["c"] = 41
        h = sight.find(scrap, "Cylinder")
        self.assertGreaterEqual(h[0]["score"], 0.95)
        h = sight.find(words(("Save", 0, 0), ("As", 40, 0)), "Save")
        self.assertLess(h[0]["score"], 0.95)

    def test_opposites_do_not_match(self):
        self.assertFalse(sight.find(words(("Enable", 0, 0)), "Delete"))
        self.assertFalse(sight.find(words(("Discard", 0, 0)), "Save changes"))

    def pick(self, ws, target, before=None, **step):
        d = object.__new__(D.Desk)
        d._prev = before and mock.Mock()
        d.reader = mock.Mock(words=lambda _a: before)
        return d._pick(sight.find(ws, target), {**step, "_t": target})

    def test_a_label_inside_a_longer_one_is_never_clicked(self):
        for ws in (words(("Save", 10, 10), ("As...", 46, 10)), words(("Saved", 10, 10)), words(("Deselect", 10, 10)), words(("Don't", 10, 10), ("save", 54, 10))):
            target = "Select" if ws[0]["t"] == "Deselect" else "Save"
            hits = sight.find(ws, target)
            self.assertIsNone(self.pick(ws, target), ws)
            if hits:
                self.assertIn(ws[0]["t"], D.Desk._suggest(hits))
        ws = words(("Save", 10, 10), ("As...", 46, 10), ("Save", 600, 400))
        self.assertIsNone(self.pick(ws, "Save", near=[20, 15]))  # not Save As, and not the one far away either
        self.assertEqual(self.pick(ws, "Save", near=[590, 380])["y"], 407)

    def test_look_alikes_are_not_the_same_label(self):
        for read, want in (("Save AI", "Save"), ("Item I", "Item 1"), ("Item 1", "Item l"), ("A1", "Al"), ("Layer 12", "Layer 11")):
            x, ws = 10, []
            for w in read.split():
                ws += words((w, x, 10))
                x += 8 * len(w) + 4
            self.assertIsNone(self.pick(ws, want), (read, want))
        self.assertIsNotNone(self.pick(words(("Fi1e", 10, 10)), "File"))

    def test_two_equal_buttons_on_one_line_are_two(self):
        ws = words(("Save", 10, 10), ("Save", 300, 10))
        with self.assertRaisesRegex(D.StepError, "appears 2 times"):
            self.pick(ws, "Save")
        self.assertEqual(self.pick(ws, "Save", nth=2)["x"], 316)
        close = words(("Save", 10, 10), ("Save", 50, 10))
        self.assertEqual(len(sight.find(close, "Save")), 2)

    def test_a_separate_tab_on_the_same_line_is_its_own_label(self):
        # FreeCAD's tabs: 1.2 letter heights apart, and the open one is lighter.
        self.assertIsNotNone(self.pick(words(("View", 10, 10), ("Data", 60, 10)), "Data"))
        ws = words(("View", 10, 10), ("Data", 52, 10))
        ws[0]["bg"], ws[1]["bg"] = 221, 255
        self.assertIsNotNone(self.pick(ws, "Data"))

    def test_misread_labels_count_only_when_the_read_was_uncertain(self):
        ws = words(("Generote", 10, 10))
        self.assertIsNone(self.pick(ws, "Generate"))
        ws[0]["c"] = 55
        self.assertIsNotNone(self.pick(ws, "Generate"))

    def test_ambiguity_stops_instead_of_guessing(self):
        ws = words(("OK", 10, 10), ("OK", 300, 200))
        with self.assertRaises(D.StepError) as e:
            self.pick(ws, "OK")
        self.assertIn("appears 2 times", str(e.exception))
        self.assertEqual(self.pick(ws, "OK", near=[290, 190])["y"], 207)
        self.assertEqual(self.pick(ws, "OK", nth=1)["y"], 17)
        self.assertIsNone(self.pick(ws, "OK", nth=5))

    def test_ambiguity_prefers_the_label_that_was_not_there_before(self):
        ws = words(("Export", 10, 10), ("Export", 300, 200))
        self.assertEqual(self.pick(ws, "Export", before=words(("Export", 10, 10)))["y"], 207)
        # Both old, both new, or an old one that moved: still a question for the caller.
        for before in (ws, words(("Other", 0, 0)), words(("Export", 10, 10), ("Export", 300, 100))):
            with self.assertRaises(D.StepError):
                self.pick(ws, "Export", before=before)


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

    def test_blank_means_nothing_drawn_yet(self):
        a = np.full((800, 1280, 4), 40, np.uint8)
        self.assertTrue(sight.is_blank(a))
        a[10:26, 10:12] = 255  # a terminal with nothing but its caret is ready
        self.assertFalse(sight.is_blank(a))

    def test_changed_tiles(self):
        a = self.screen()
        b = a.copy()
        self.assertFalse(sight.changed_tiles(a, b).any())
        b[100, 200] = 255
        self.assertEqual(int(sight.changed_tiles(a, b).sum()), 1)
        self.assertEqual(sight.tiles_bbox(sight.changed_tiles(a, b), 480, 200), (192, 96, 16, 16))

    def test_labels_in_every_style(self):
        """Selected text, highlighted rows, pills and dark buttons, as a browser draws them."""
        sys.path.insert(0, str(Path(__file__).parent))
        import labels

        for sheet, least in ((1, 145), (4, 145)):
            r = labels.score(sheet)
            self.assertGreaterEqual(sum(r["hit"].values()), least, r["missed"])
            self.assertEqual(r["wrong"], [])


class OneLabel(unittest.TestCase):
    """What counts as one control: the gap, the background, and pictures that read like letters."""

    def words(self, *ws):
        return [{"t": t, "x": x, "y": y, "w": w, "h": h, "c": c, "bg": bg} for t, x, y, w, h, c, bg in ws]

    def sure(self, ws, t):
        return [h["text"] for h in sight.find(ws, t) if h["sure"]]

    def test_part_of_a_label_that_is_selected_is_still_part_of_it(self):
        ws = self.words(("Save", 10, 10, 28, 10, 96, 90), ("As", 42, 10, 14, 10, 96, 255))
        self.assertEqual(self.sure(ws, "Save"), [])
        self.assertEqual(self.sure(ws, "Save As"), ["Save As"])

    def test_two_buttons_do_not_make_one_label(self):
        for gap, bg in ((8, 200), (14, 90)):
            ws = self.words(("Save", 10, 10, 28, 10, 96, 90), ("As", 38 + gap, 10, 14, 10, 96, bg))
            self.assertEqual((self.sure(ws, "Save As"), self.sure(ws, "Save")), ([], ["Save"] if bg == 200 else self.sure(ws, "Save")))

    def test_pictures_beside_a_label(self):
        # Sizes as measured in FreeCAD: the X on its Close button, and the cylinder read as an a.
        self.assertEqual(self.sure(self.words(("X", 10, 9, 12, 12, 92, 240), ("Close", 27, 10, 29, 9.3, 96, 240)), "Close"), ["Close"])
        self.assertEqual(self.sure(self.words(("a", 10, 6, 14, 15, 85, 240), ("Cylinder", 30, 10, 44, 12, 96, 240)), "Cylinder"), ["Cylinder"])
        # The grey folder on a disabled Open button; the same letters read clearly, or as wide as a word is, stay a word.
        for w, c, ok in ((13.7, 37, True), (13.7, 90, False), (24, 37, False)):
            self.assertEqual(self.sure(self.words(("was", 10, 7.3, w, 15.7, c, 218), ("Open", 13 + w, 10, 29, 12.3, 93, 218)), "Open"), ["Open"] if ok else [], (w, c))

    def test_real_one_letter_words_belong_to_the_label(self):
        for a, b in ((("Scale", 10, 10, 30, 9, 96, 40), ("X", 44, 10, 8, 9, 96, 40)), (("5", 10, 10, 6, 9, 96, 40), ("Items", 20, 10, 30, 9, 96, 40))):
            ws = self.words(a, b)
            self.assertEqual((self.sure(ws, "Scale"), self.sure(ws, "Items")), ([], []))

    def test_equally_near_labels_stay_ambiguous(self):
        d = object.__new__(D.Desk)
        d._prev = None
        ws = self.words(("Save", 10, 10, 28, 10, 96, 90), ("Save", 210, 10, 28, 10, 96, 90))
        with self.assertRaisesRegex(D.StepError, "equally near"):
            d._pick(sight.find(ws, "Save"), {"_t": "Save", "near": [124, 15]})
        self.assertEqual(d._pick(sight.find(ws, "Save"), {"_t": "Save", "near": [60, 15]})["x"], 24)


class Copying(unittest.TestCase):
    def desk(self, text, arrives=True):
        d = object.__new__(D.Desk)
        d._stop = threading.Event()
        d.wl = mock.Mock(clip_serial=1, clipboard=lambda: text)
        d.wl.key.side_effect = lambda k: setattr(d.wl, "clip_serial", 2) if arrives and "c" in k.split("+") else None
        return d

    def test_text_comes_back_exactly(self):
        d = self.desk("Invoice 0O1lI\n")
        self.assertEqual(d._copy("all", "ctrl+c", 1), "copied: Invoice 0O1lI\n")
        self.assertEqual([c.args[0] for c in d.wl.key.call_args_list], ["ctrl+a", "ctrl+c"])
        self.assertIn("first 8000 of 9001", self.desk("x" * 9001)._copy("selection", "ctrl+c", 1))

    def test_nothing_or_no_text_is_an_error_not_an_old_clipboard(self):
        with self.assertRaisesRegex(D.StepError, "copied nothing"):
            self.desk("left over from before", arrives=False)._copy("selection", "ctrl+c", 0.05)
        with self.assertRaisesRegex(D.StepError, "not text"):
            self.desk(None)._copy("selection", "ctrl+c", 1)


class Settling(unittest.TestCase):
    def desk(self, frames):
        d = object.__new__(D.Desk)
        it = iter(frames)
        last = [None]

        def cap():
            last[0] = next(it, last[0])
            return last[0]

        d.wl = mock.Mock(capture=cap)
        d.last = d._prev = None
        d._stop = threading.Event()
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

    def tiles(self, *on):
        a = np.zeros((160, 160, 4), np.uint8)
        for i, v in on:
            a[(i // 10) * 16:(i // 10) * 16 + 16, (i % 10) * 16:(i % 10) * 16 + 16] = v
        return frame(a)

    def test_a_growing_progress_bar_is_waited_for(self):
        start = self.tiles()
        steps = [self.tiles((90, 9), (91, 9), (92, 9), (93, 9), (94, 9), (95, 9), *((i, 200) for i in range(n))) for n in range(20)]
        got, _ = self.desk([start, *steps]).settle(start, react=0.5, quiet=0.03, cap=3)
        self.assertEqual(got.data, steps[-1].data)

    def test_a_blinking_caret_is_not_waited_for_but_told(self):
        start = self.tiles()
        blink = [self.tiles((90, 9), (91, 9), (92, 9), (93, 9), (94, 9), (5, 200 if n % 2 else 0)) for n in range(400)]
        d = self.desk([start, *blink])
        t = time.monotonic()
        _, moving = d.settle(start, react=0.5, quiet=0.05, cap=3)
        self.assertLess(time.monotonic() - t, 1.5)
        self.assertEqual((moving, d.restless), (False, True))


class Waiting(Settling):
    def test_long_wait_ends_once_the_app_is_idle(self):
        a, b = self.f(0), self.f(200)
        d = self.desk([a] * 5 + [b])
        d.last, d.busy, d.screen = a, lambda: False, mock.Mock(windows=lambda: [])
        t = time.monotonic()
        self.assertIn("app idle", d._pause(20))
        self.assertLess(time.monotonic() - t, 4)

    def test_long_wait_for_something_that_looks_idle_is_kept(self):
        a, b = self.f(0), self.f(200)
        for frames, rect in (([a], None), ([a] * 5 + [b], [0, 80, 160, 80])):  # nothing appeared; an empty pane is up
            d = self.desk(frames)
            d.last, d.busy = a, lambda: False
            d.screen = mock.Mock(windows=lambda rect=rect: [{"rect": rect}] if rect else [])
            t = time.monotonic()
            self.assertEqual(d._pause(4.5), "")
            self.assertGreater(time.monotonic() - t, 4.3)

    def test_long_wait_is_kept_while_the_app_works(self):
        a = self.f(0)
        d = self.desk([a])
        d.last, d.busy = a, lambda: True
        t = time.monotonic()
        self.assertEqual(d._pause(2.5), "")
        self.assertGreater(time.monotonic() - t, 2.3)

    def test_a_window_title_counts_as_there(self):
        full, empty = self.f(200), self.f(0)
        for frame_, ok in ((full, True), (empty, False)):
            d = self.desk([frame_])
            d.last, d._hits, d._suggest, d.look = frame_, lambda t: [], lambda h: "", lambda d=d: None
            d.screen = mock.Mock(windows=lambda: [{"title": "Export Audio", "app": "audacity", "rect": [0, 0, 160, 160]}])
            if ok:
                self.assertIn("Export Audio", d._wait_text("export audio", 1))
            else:  # open, but nothing drawn in it yet
                with self.assertRaises(D.StepError):
                    d._wait_text("Export Audio", 0.3)
        self.assertIsNone(d._titled("Port Audio"))  # whole words
        self.assertIsNotNone(d._titled("Export"))
        self.assertIsNone(d._titled("Export", whole=True))  # wait_gone: another window's longer title does not hold it up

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
        k._kbd, k._extra, k.sent, k._down, k._up, k.broken = 9, {}, [], [], [], False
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
    def test_ends_with_a_client_that_stopped_reading(self):
        p = subprocess.Popen([sys.executable, str(Path(__file__).resolve().parents[1] / "bin/agent-desk-mcp")], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.addCleanup(p.stdout.close)
        self.addCleanup(p.kill)
        p.stdin.write(b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}\n' * 100)  # far more than the pipe holds
        p.stdin.close()
        self.assertEqual(p.wait(11), 0)

    def test_close_stops_a_batch_even_when_every_worker_waits_behind_it(self):
        srv = desk_mcp.Server()
        d = mock.Mock()
        d.do.side_effect = lambda _steps: stopped.wait(5)
        stopped = threading.Event()
        d.cancel.side_effect = stopped.set
        srv.desks["main"] = d
        srv.writer = None
        with mock.patch.object(srv, "send"):
            for i in range(20):
                srv.handle({"id": i, "method": "tools/call", "params": {"name": "desk_do", "arguments": {"steps": []}}})
            srv.handle({"id": 99, "method": "tools/call", "params": {"name": "desk_close", "arguments": {}}})
            self.assertTrue(stopped.wait(1))
            srv.pool.shutdown(wait=True)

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
