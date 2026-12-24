"""
Direct Wayland eyes and hands for a private sandbox compositor. Standard library only.

One persistent connection per sandbox carries a virtual pointer, a virtual keyboard and screen capture. Input goes to
the compositor's own seat, exactly like a physical mouse and keyboard plugged into that sandbox, so it reaches anything
on the sandbox's screen: popup menus, combo lists, icon toolbars, OpenGL canvases, X11 windows. No accessibility tree,
window id, focus grab or element token is involved.

Safety: `WaylandDesk` only opens a socket below the desk's runtime folder, and before sending anything it asks the
kernel who answered: the other end must live in this desk's own PID namespace. The user's own compositor fails both
checks, so nothing here can move the real cursor or type into a real window.
"""

from __future__ import annotations

import array
import contextlib
import ctypes
import ctypes.util
import functools
import mmap
import os
import socket
import struct
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterator


from .hypr_ipc import check_peer
from .poll import ready

BTN = {"left": 0x110, "right": 0x111, "middle": 0x112}
MODS = {"shift": (42, 1), "ctrl": (29, 4), "control": (29, 4), "alt": (56, 8), "super": (125, 64), "meta": (125, 64), "win": (125, 64), "cmd": (125, 64)}

# evdev codes for a US layout: char -> (code, needs shift)
_ROWS = [("1234567890-=", "!@#$%^&*()_+", 2), ("qwertyuiop[]", "QWERTYUIOP{}", 16), ("asdfghjkl;'`", 'ASDFGHJKL:"~', 30), ("\\zxcvbnm,./", "|ZXCVBNM<>?", 43)]
CHARS: dict[str, tuple[int, bool]] = {" ": (57, False), "\n": (28, False), "\t": (15, False)}
for _lo, _hi, _base in _ROWS:
    for _i, (_a, _b) in enumerate(zip(_lo, _hi)):
        CHARS[_a] = (_base + _i, False)
        CHARS[_b] = (_base + _i, True)

KEYS = {
    "enter": 28, "return": 28, "esc": 1, "escape": 1, "tab": 15, "space": 57, "backspace": 14, "delete": 111, "del": 111,
    "insert": 110, "home": 102, "end": 107, "pageup": 104, "page_up": 104, "pagedown": 109, "page_down": 109, "up": 103,
    "down": 108, "left": 105, "right": 106, "menu": 127, "capslock": 58, "print": 99, "plus": 13, "minus": 12,
    **{f"f{i}": 58 + i for i in range(1, 11)}, "f11": 87, "f12": 88,
    **{f"kp{n}": c for n, c in zip("7894561230", (71, 72, 73, 75, 76, 77, 79, 80, 81, 82))}, "kpenter": 96, "kpdot": 83,
}
# evdev codes with no meaning on a normal keyboard, borrowed for characters the US layout lacks.
_SPARE = list(range(183, 195)) + list(range(195, 206)) + list(range(231, 240))


class WaylandError(RuntimeError):
    pass


def parse_key(combo: str) -> tuple[tuple[str, ...], int | None]:
    """`ctrl+shift+s` -> (modifiers, key code). The code is None for a modifier pressed on its own."""
    raw = combo.strip()
    if not raw:
        raise ValueError("empty key")
    parts = [p for p in raw.replace("++", "+plus").split("+") if p] if raw != "+" else ["plus"]
    *mods, last = parts
    mods = [m.lower() for m in mods]
    bad = [m for m in mods if m not in MODS]
    if bad:
        raise ValueError(f"unknown modifier {bad[0]!r} in {combo!r}")
    low = last.lower()
    if low in MODS and not mods:
        return (low,), None
    if low in KEYS:
        code, shift = KEYS[low], low == "plus"
    elif len(last) == 1 and last in CHARS:
        code, shift = CHARS[last if not mods or not last.isalpha() else low]
    else:
        raise ValueError(f"unknown key {last!r} in {combo!r}")
    if shift and "shift" not in mods:
        mods.append("shift")
    return tuple(mods), code


def peer_ns(pid: int) -> int:
    """The PID namespace a process lives in. Every desk has its own."""
    try:
        return os.stat(f"/proc/{pid}/ns/pid").st_ino
    except OSError:
        return 0


def _pad(n: int) -> int:
    return (n + 3) & ~3


def _wstr(s: str) -> bytes:
    b = s.encode() + b"\0"
    return struct.pack("<I", len(b)) + b.ljust(_pad(len(b)), b"\0")


@functools.cache
def us_keymap() -> str:
    lib = ctypes.CDLL(ctypes.util.find_library("xkbcommon") or "libxkbcommon.so.0")
    lib.xkb_context_new.restype = ctypes.c_void_p
    lib.xkb_keymap_new_from_names.restype = ctypes.c_void_p
    lib.xkb_keymap_new_from_names.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int]
    lib.xkb_keymap_get_as_string.restype = ctypes.c_void_p
    lib.xkb_keymap_get_as_string.argtypes = [ctypes.c_void_p, ctypes.c_int]

    class Names(ctypes.Structure):
        _fields_ = [(n, ctypes.c_char_p) for n in ("rules", "model", "layout", "variant", "options")]

    names = Names(b"evdev", b"pc105", b"us", b"", b"")
    km = lib.xkb_keymap_new_from_names(lib.xkb_context_new(0), ctypes.byref(names), 0)
    if not km:
        raise WaylandError("libxkbcommon could not build a US keymap")
    return ctypes.string_at(lib.xkb_keymap_get_as_string(km, 1)).decode()


# wl_shm / DRM format -> (bytes per pixel, position of B, G, R in memory)
_FORMATS = {0: (4, 0, 1, 2), 1: (4, 0, 1, 2), 0x34324258: (4, 2, 1, 0), 0x34324241: (4, 2, 1, 0), 0x34324752: (3, 0, 1, 2), 0x34324742: (3, 2, 1, 0)}


def _to_bgrx(data: bytes, fmt: int, w: int, h: int, stride: int, flipped: bool) -> bytes:
    if fmt not in _FORMATS:
        raise WaylandError(f"unsupported capture format {fmt:#x}")
    n, b, g, r = _FORMATS[fmt]
    if (n, b, stride, flipped) == (4, 0, w * 4, False):
        return data
    import numpy as np

    a = np.frombuffer(data, np.uint8).reshape(h, stride)[:, :w * n].reshape(h, w, n)
    out = np.zeros((h, w, 4), np.uint8)
    out[..., 0], out[..., 1], out[..., 2] = a[..., b], a[..., g], a[..., r]
    return (out[::-1] if flipped else out).tobytes()


class Frame:
    """One captured screen, 4 bytes per pixel (B, G, R, X)."""

    __slots__ = ("w", "h", "data", "t")

    def __init__(self, w: int, h: int, data: bytes, t: float):
        self.w, self.h, self.data, self.t = w, h, data, t

    def image(self) -> Any:
        from PIL import Image

        return Image.frombuffer("RGB", (self.w, self.h), self.data, "raw", "BGRX", self.w * 4, 1)

    def array(self) -> Any:
        import numpy as np

        return np.frombuffer(self.data, np.uint8).reshape(self.h, self.w, 4)


class WaylandDesk:
    pointer_file: Path | None = None
    _press = (0, 0, 0.0)  # where and when a button last went down
    _clock = (0.0, 0.0)  # real time of the last event, and the time that was written on it
    _clicked = -9.0  # the time written on the last click

    def __init__(self, socket_path: str | Path, *, allowed_root: str | Path, ns: int, input: bool = True):
        real, root = Path(socket_path).resolve(), Path(allowed_root).resolve()
        if root == Path("/") or root == Path(f"/run/user/{os.getuid()}") or root not in real.parents:
            raise WaylandError(f"refusing to open {real}: not inside the sandbox runtime directory")
        self._lock = threading.RLock()
        self._s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._s.settimeout(5)
        self.broken = False
        self._shm_cache = None
        try:
            self._s.connect(str(real))
            try:
                check_peer(self._s, ns or -1)
            except OSError as exc:
                raise WaylandError(f"refusing to use {real}: {exc}") from exc
            self._setup(input)
        except BaseException:
            self.close()
            raise

    def _setup(self, input: bool) -> None:
        self._buf = b""
        self._next = 2
        self._free: list[int] = []
        self._down: list[tuple[str, int]] = []  # keys and buttons held, as far as the compositor has confirmed
        self._up: list[tuple[str, int]] = []  # let go, but not confirmed yet
        self._on: dict[int, Callable[[int, bytes], None]] = {1: self._display_event}
        self._globals: dict[str, tuple[int, int]] = {}
        self._shm_cache: tuple[tuple[int, int, int, int], mmap.mmap, int] | None = None
        self.size = (0, 0)
        self.pos = (0, 0)
        self._extra: dict[str, int] = {}

        reg = self._new(self._registry_event)
        self._send(1, 1, struct.pack("<I", reg))
        self._roundtrip()
        need = ("wl_seat", "wl_output", "wl_shm", "zwlr_virtual_pointer_manager_v1", "zwp_virtual_keyboard_manager_v1", "zwlr_screencopy_manager_v1")
        missing = [n for n in need if n not in self._globals]
        if missing:
            raise WaylandError(f"compositor lacks {', '.join(missing)}")
        self._reg = reg
        self._seat = self._bind("wl_seat", 1)
        self._output = self._bind("wl_output", 1, self._output_event)
        self._shm = self._bind("wl_shm", 1)
        if self._globals["zwlr_screencopy_manager_v1"][1] < 3:
            raise WaylandError("compositor is too old: screen capture protocol version 3 is needed")
        self._copy = self._bind("zwlr_screencopy_manager_v1", 3)
        if not input:
            self._roundtrip()
            return
        vpm, vkm = self._bind("zwlr_virtual_pointer_manager_v1", 1), self._bind("zwp_virtual_keyboard_manager_v1", 1)
        self._ptr, self._kbd = self._new(), self._new()
        self._send(vpm, 0, struct.pack("<II", self._seat, self._ptr))
        self._send(vkm, 0, struct.pack("<II", self._seat, self._kbd))
        self._base_keymap = us_keymap()
        self._upload_keymap()
        self._clip_setup()
        self._roundtrip()

    # -- wire ---------------------------------------------------------------------------------------------------
    def _new(self, handler: Callable[[int, bytes], None] | None = None) -> int:
        i = self._free.pop() if self._free else self._next
        self._next += i == self._next
        self._on[i] = handler or (lambda _o, _b: None)
        return i

    def _break(self) -> None:
        """The stream can no longer be trusted. Hanging up also removes this client's virtual mouse and keyboard."""
        self.broken = True
        self.close()

    def _send(self, obj: int, op: int, body: bytes = b"", fd: int | None = None) -> None:
        if self.broken:
            raise WaylandError("the connection to the desk was lost")
        msg = struct.pack("<II", obj, ((8 + len(body)) << 16) | op) + body
        try:
            if fd is not None:  # the descriptor travels with the first byte; the rest must follow without it
                msg = msg[self._s.sendmsg([msg], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", [fd]))]):]
            if msg:
                self._s.sendall(msg)
        except OSError as exc:
            self._break()
            raise WaylandError(f"the desk stopped responding ({exc})") from exc

    def _pump(self, timeout: float) -> bool:
        if self.broken:
            raise WaylandError("the connection to the desk was lost")
        try:
            if not ready(self._s, timeout):
                return False
            chunk = self._s.recv(65536)
        except OSError as exc:
            self._break()
            raise WaylandError(f"the desk stopped responding ({exc})") from exc
        if not chunk:
            self._break()
            raise WaylandError("the desk's compositor closed the connection")
        self._buf += chunk
        while len(self._buf) >= 8:
            obj, so = struct.unpack_from("<II", self._buf)
            size = so >> 16
            if size < 8 or size % 4:
                self._break()
                raise WaylandError(f"malformed message from the compositor (size {size})")
            if len(self._buf) < size:
                break
            body, self._buf = self._buf[8:size], self._buf[size:]
            h = self._on.get(obj)
            if h:
                h(so & 0xFFFF, body)
        return True

    def _until(self, done: Callable[[], bool], timeout: float, what: str) -> None:
        end = time.monotonic() + timeout
        while not done():
            left = end - time.monotonic()
            if left <= 0:
                raise WaylandError(f"timed out waiting for {what}")
            self._pump(left)

    def _roundtrip(self) -> None:
        hit: list[int] = []
        cb = self._new(lambda _o, _b: hit.append(1))
        self._send(1, 0, struct.pack("<I", cb))
        sent = len(self._up)
        try:
            self._until(lambda: bool(hit), 5, "the compositor")
        except WaylandError:
            self._break()
            raise
        for k in self._up[:sent]:
            self._down.remove(k)
        del self._up[:sent]

    def sync(self) -> None:
        with self._lock:
            self._roundtrip()

    def _bind(self, iface: str, ver: int, handler: Callable[[int, bytes], None] | None = None) -> int:
        name, have = self._globals[iface]
        i = self._new(handler)
        self._send(self._reg, 0, struct.pack("<I", name) + _wstr(iface) + struct.pack("<II", min(ver, have), i))
        return i

    def _display_event(self, op: int, b: bytes) -> None:
        if op == 0:
            obj, code, n = struct.unpack_from("<III", b)
            self._break()
            raise WaylandError(f"protocol error on object {obj} code {code}: {b[12:12 + n - 1].decode(errors='replace')}")
        if op == 1:  # delete_id: the compositor has forgotten this object, so its number may be used again
            i = struct.unpack_from("<I", b)[0]
            if self._on.pop(i, None):
                self._free.append(i)

    def _registry_event(self, op: int, b: bytes) -> None:
        if op == 0:
            name, n = struct.unpack_from("<II", b)
            iface = b[8:8 + n - 1].decode()
            self._globals.setdefault(iface, (name, struct.unpack_from("<I", b, 8 + _pad(n))[0]))

    def _output_event(self, op: int, b: bytes) -> None:
        if op == 1:
            flags, w, h, _hz = struct.unpack("<Iiii", b)
            if flags & 1:
                self.size = (w, h)

    # -- eyes ---------------------------------------------------------------------------------------------------
    def capture(self) -> Frame:
        with self._lock:
            info: dict[str, Any] = {}

            def ev(op: int, b: bytes) -> None:
                if op == 0:
                    info["buf"] = struct.unpack("<IIII", b)
                elif op == 1:
                    info["flags"] = struct.unpack("<I", b)[0]
                elif op == 2:
                    info["ready"] = True
                elif op == 3:
                    info["failed"] = True
                elif op == 6:
                    info["done"] = True

            fr = self._new(ev)
            self._send(self._copy, 0, struct.pack("<IiI", fr, 0, self._output))
            try:
                self._until(lambda: "done" in info or "failed" in info, 3, "a screen capture")
                if "buf" not in info:
                    raise WaylandError("screen capture was refused")
                fmt, w, h, stride = info["buf"]
                mm, buf = self._shm_buffer(info["buf"])
                self._send(fr, 0, struct.pack("<I", buf))
                self._until(lambda: "ready" in info or "failed" in info, 3, "a screen capture")
            finally:
                if not self.broken:
                    self._send(fr, 1)  # its number comes back through delete_id
            if "failed" in info:
                raise WaylandError("screen capture failed")
            self.size = (w, h)
            return Frame(w, h, _to_bgrx(mm[:], fmt, w, h, stride, bool(info.get("flags", 0) & 1)), time.monotonic())

    def _shm_buffer(self, spec: tuple[int, int, int, int]) -> tuple[mmap.mmap, int]:
        if self._shm_cache and self._shm_cache[0] == spec:
            return self._shm_cache[1], self._shm_cache[2]
        fmt, w, h, stride = spec
        size = stride * h
        if not (0 < w <= 16384 and 0 < h <= 16384 and w <= stride <= w * 16):
            raise WaylandError(f"unreasonable capture size {w}x{h}, stride {stride}")
        old, self._shm_cache = self._shm_cache, None
        if old:
            self._send(old[2], 0)
            old[1].close()
        fd = os.memfd_create("agent-frame", os.MFD_CLOEXEC)
        try:
            os.ftruncate(fd, size)
            mm = mmap.mmap(fd, size)
            pool, buf = self._new(), self._new()
            self._send(self._shm, 0, struct.pack("<Ii", pool, size), fd)
            self._send(pool, 0, struct.pack("<IiiiiI", buf, 0, w, h, stride, fmt))
            self._send(pool, 1)
        finally:
            os.close(fd)
        self._shm_cache = (spec, mm, buf)
        return mm, buf

    # -- hands --------------------------------------------------------------------------------------------------
    def _ms(self) -> int:
        """The time written on the next event. Runs with the clock, but may be ahead of it: see `_apart`."""
        now = time.monotonic()
        gone = now - self._clock[0]
        t = self._clock[1] + gone
        if t > now and gone > 0.1:  # a pause: let the real time catch up
            t = max(now, self._clock[1] + 0.1)
        self._clock = (now, max(t, now))
        return int(self._clock[1] * 1000) & 0xFFFFFFFF

    def _apart(self) -> None:
        """
        Toolkits judge clicks by the time written on them. GTK 3 ignores one on a menu item less than half a second
        after the menu opened, and two in one place within 0.4 s are a double click. So clicks that are meant one by one
        say they are 0.6 s apart, and nobody has to wait for it.
        """
        self._ms()
        now, t = self._clock
        self._clock = (now, max(t, self._clicked + 0.602))  # a little more, as the time sent is cut to whole ms
        self._clicked = self._clock[1]

    def _frame(self) -> None:
        self._send(self._ptr, 4)

    @contextlib.contextmanager
    def _gesture(self) -> Iterator[None]:
        """Whatever goes wrong half way, no key or button stays down."""
        with self._lock:
            try:
                yield
            except BaseException:
                try:
                    if not self.broken:
                        self._s.settimeout(0.5)
                        self._release(self._down)
                except (WaylandError, OSError):
                    pass
                self._break()
                raise

    def _release(self, down: list[tuple[str, int]]) -> None:
        for kind, code in reversed(down):
            self._send(self._ptr if kind == "b" else self._kbd, 2 if kind == "b" else 1, struct.pack("<III", self._ms(), code, 0))
        self._set_mods(0)
        self._frame()

    def take_over(self, broken: "WaylandDesk") -> None:
        """
        Let go of whatever a broken connection was holding. sway does that by itself when the connection ends; on
        Hyprland the app would go on seeing Shift held, or repeat a letter for ever.
        """
        with self._gesture():
            self._down = list(dict.fromkeys(broken._down))  # kept if this connection breaks as well
            self._release(self._down)
            self._up = list(self._down)
            self._roundtrip()

    def _hold(self, kind: str, code: int, down: bool) -> None:
        if down:
            self._down.append((kind, code))
        elif self._down.count((kind, code)) > self._up.count((kind, code)):
            self._up.append((kind, code))  # forgotten once the compositor has answered: until then it may be lost

    def _note(self) -> None:
        """
        Where the pointer is, for viewers to draw. They cannot ask the compositor for a picture with it: from then on
        it would be in every picture, over the very text being read.
        """
        if self.pointer_file:
            with contextlib.suppress(OSError):
                fd = os.open(self.pointer_file, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
                try:
                    os.pwrite(fd, b"%5d %5d %5d %5d %16.3f\n" % (*self.pos, *self._press), 0)
                finally:
                    os.close(fd)

    def move(self, x: float, y: float) -> None:
        with self._lock:
            w, h = self.size
            x, y = max(0, min(w - 1, int(round(x)))), max(0, min(h - 1, int(round(y))))
            self._send(self._ptr, 1, struct.pack("<IIIII", self._ms(), x, y, w, h))
            self._frame()
            self.pos = (x, y)
            self._note()

    def button(self, name: str, down: bool) -> None:
        with self._gesture():
            if down:
                self._hold("b", BTN[name], True)
            self._send(self._ptr, 2, struct.pack("<III", self._ms(), BTN[name], int(down)))
            self._frame()
            if not down:
                self._hold("b", BTN[name], False)
            else:
                self._press = (*self.pos, time.monotonic())
                self._note()

    def click(self, x: float, y: float, *, button: str = "left", count: int = 1, mods: tuple[str, ...] = (), heed: Callable[[], bool] = lambda: True) -> bool:
        with self._gesture():
            # Arrive one pixel off, then land: toolkits that need a hover before a press (Blender, some menus) get one.
            # `heed` returns once the app has dealt with it: Blender ignores a press that comes while it redraws the button.
            # It may also say that this is not the place any more. Then nothing is pressed, and the answer is False.
            if self.pos != (int(round(x)), int(round(y))):
                self.move(x - 1 if x >= 1 else x + 1, y)
                self._roundtrip()
                time.sleep(0.006)
            self.move(x, y)
            self._roundtrip()
            time.sleep(0.006)
            if not heed():
                return False
            self._apart()
            self._mods_down(mods)
            for i in range(count):
                if i:
                    time.sleep(0.04)
                self.button(button, True)
                time.sleep(0.008)
                self.button(button, False)
            self._mods_up(mods)
            self._roundtrip()
            return True

    def drag(self, pts: list[tuple[float, float]], *, button: str = "left", mods: tuple[str, ...] = (), heed: Callable[[], None] = lambda: time.sleep(0.04)) -> None:
        """
        `heed` returns once the app has dealt with what it was sent. An app takes hold of a thing when the pointer has
        moved a little, and looks for a place to drop it while it moves on. If all of that is in its queue when the
        button comes up, as on a busy machine, it sees a click and a jump.
        """
        with self._gesture():
            self.move(*pts[0])
            self._roundtrip()
            time.sleep(0.01)
            self._mods_down(mods)
            self.button(button, True)
            heed()
            last = time.monotonic()
            for n, ((x0, y0), (x1, y1)) in enumerate(zip(pts, pts[1:])):
                steps = max(6, min(40, int(max(abs(x1 - x0), abs(y1 - y0)) / 12)))
                for i in range(1, steps + 1):
                    self.move(x0 + (x1 - x0) * i / steps, y0 + (y1 - y0) * i / steps)
                    if (n == 0 and i in (2, 4)) or i == steps and time.monotonic() - last > 0.08:
                        heed()
                        last = time.monotonic()
                    else:
                        time.sleep(0.004)
            self.move(pts[-1][0] - 1 if pts[-1][0] >= 1 else pts[-1][0] + 1, pts[-1][1])
            heed()
            self.move(*pts[-1])  # some places take a drop only once the pointer has moved over them
            heed()
            self.button(button, False)
            self._mods_up(mods)
            self._roundtrip()

    def scroll(self, x: float, y: float, *, dy: int = 0, dx: int = 0) -> None:
        """Positive dy scrolls down, positive dx scrolls right. One unit is one wheel notch."""
        with self._gesture():
            self.move(x, y)
            self._roundtrip()
            for axis, n in ((0, dy), (1, dx)):
                step = 1 if n > 0 else -1
                for _ in range(abs(int(n))):
                    self._send(self._ptr, 5, struct.pack("<I", 0))
                    self._send(self._ptr, 7, struct.pack("<IIii", self._ms(), axis, step * 15 * 256, step))
                    self._frame()
                    time.sleep(0.008)
            self._roundtrip()

    # -- keyboard -----------------------------------------------------------------------------------------------
    def _upload_keymap(self) -> None:
        text = self._base_keymap
        if self._extra:
            names = {}
            import re

            for m in re.finditer(r"<(\w+)>\s*=\s*(\d+);", text):
                names[int(m.group(2))] = m.group(1)
            lines, codes = [], []
            for ch, code in self._extra.items():
                nm = names.get(code + 8)
                if nm is None:
                    nm = f"X{code}"
                    codes.append(f"\t<{nm}> = {code + 8};\n")
                lines.append(f"\toverride key <{nm}> {{ [ U{ord(ch):04X} ] }};\n")
            if codes:
                i = text.index("xkb_keycodes")
                i = text.index("};", i)
                text = text[:i] + "".join(codes) + text[i:]
            i = text.index("{", text.index("xkb_symbols")) + 1
            end = text.rindex("};", i, text.rindex("};"))
            for ch, code in self._extra.items():
                nm = names.get(code + 8)
                if nm:
                    text = re.sub(rf"\n\s*key <{nm}>\s*\{{[^;]*\}};", "", text)
            end = text.rindex("};", 0, text.rindex("};"))
            text = text[:end] + "".join(ln.replace("override ", "") for ln in lines) + text[end:]
        blob = text.encode() + b"\0"
        fd = os.memfd_create("agent-keymap", os.MFD_CLOEXEC)
        try:
            os.write(fd, blob)
            self._send(self._kbd, 0, struct.pack("<II", 1, len(blob)), fd)
        finally:
            os.close(fd)

    def _key(self, code: int, down: bool) -> None:
        if down:
            self._hold("k", code, True)
        self._send(self._kbd, 1, struct.pack("<III", self._ms(), code, int(down)))
        if not down:
            self._hold("k", code, False)

    def _set_mods(self, mask: int) -> None:
        self._send(self._kbd, 2, struct.pack("<IIII", mask, 0, 0, 0))

    def _mods_down(self, mods: tuple[str, ...]) -> None:
        mask = 0
        for m in mods:
            mask |= MODS[m][1]
            self._key(MODS[m][0], True)
        if mods:
            self._set_mods(mask)

    def _mods_up(self, mods: tuple[str, ...]) -> None:
        for m in reversed(mods):
            self._key(MODS[m][0], False)
        if mods:
            self._set_mods(0)

    def key(self, combo: str, *, hold: float = 0.006) -> None:
        """Press one key or chord such as `Return`, `ctrl+shift+s`, `alt+F4`, `ctrl++`."""
        mods, code = parse_key(combo)
        with self._gesture():
            self._mods_down(mods)
            if code is not None:
                self._key(code, True)
            time.sleep(hold)
            if code is not None:
                self._key(code, False)
            self._mods_up(mods)
            self._roundtrip()

    def type(self, text: str, *, delay: float = 0.0015) -> None:
        with self._gesture():
            new = [c for c in dict.fromkeys(text) if c not in CHARS and c not in self._extra and c != "\r"]
            if new:
                if len(self._extra) + len(new) > len(_SPARE):
                    self._extra.clear()
                    new = [c for c in dict.fromkeys(text) if c not in CHARS and c != "\r"]
                if len(new) > len(_SPARE):
                    for i in range(0, len(text), len(_SPARE)):
                        self.type(text[i:i + len(_SPARE)], delay=delay)
                    return
                free = [c for c in _SPARE if c not in self._extra.values()]
                self._extra.update(zip(new, free))
                self._upload_keymap()
                self._roundtrip()
                time.sleep(0.03)
            shifted = False
            for ch in text:
                if ch == "\r":
                    continue
                code, sh = CHARS.get(ch) or (self._extra[ch], False)
                if sh != shifted:
                    self._key(42, sh)
                    self._set_mods(1 if sh else 0)
                    shifted = sh
                self._key(code, True)
                self._key(code, False)
                if delay:
                    time.sleep(delay)
            if shifted:
                self._key(42, False)
                self._set_mods(0)
            self._roundtrip()

    # -- clipboard ----------------------------------------------------------------------------------------------
    def _clip_setup(self) -> None:
        self._offers: dict[int, list[str]] = {}
        self.clip_serial, self._clip = 0, 0  # how often the clipboard changed, and the current offer
        name = next((n for n in ("ext_data_control_manager_v1", "zwlr_data_control_manager_v1") if n in self._globals), None)
        if not name:
            return

        def offer(i: int) -> Callable[[int, bytes], None]:
            def ev(op: int, b: bytes) -> None:
                if op == 0:
                    self._offers[i].append(b[4:4 + struct.unpack_from("<I", b)[0] - 1].decode(errors="replace"))
            return ev

        def device(op: int, b: bytes) -> None:
            i = struct.unpack_from("<I", b)[0] if len(b) >= 4 else 0
            if op == 0:  # a new offer; its types follow
                self._offers[i] = []
                self._on[i] = offer(i)
            elif op == 1:  # it is now what paste would give
                old, self._clip = self._clip, i
                self.clip_serial += 1
                if old and old != i:
                    self._send(old, 1)
                    self._offers.pop(old, None)
                    self._on.pop(old, None)

        mgr, dev = self._bind(name, 1), self._new(device)
        self._send(mgr, 1, struct.pack("<II", dev, self._seat))

    def clipboard(self, limit: int = 1 << 24, timeout: float = 5.0) -> str | None:
        """
        The text on this desk's own clipboard, exactly as the app put it there. None if it holds no text. Never a part
        of it: TimeoutError if the app does not finish, ValueError above `limit` bytes.
        """
        with self._lock:
            self._roundtrip()
            kinds = self._offers.get(self._clip, [])
            mime = next((m for m in ("text/plain;charset=utf-8", "UTF8_STRING", "text/plain", "STRING") if m in kinds), None)
            if not mime:
                return None
            r, w = os.pipe2(os.O_CLOEXEC)
            os.set_blocking(r, False)  # only our end: an app writing to a full pipe must wait, not lose the rest
            try:
                try:
                    self._send(self._clip, 0, _wstr(mime), w)
                finally:
                    os.close(w)
                out, end = bytearray(), time.monotonic() + timeout
                while ready(r, end - time.monotonic()):
                    chunk = os.read(r, 1 << 20)
                    if not chunk:
                        return out.decode(errors="replace")
                    out += chunk
                    if len(out) > limit:
                        raise ValueError("more text than can be copied at once")
                raise TimeoutError("the app did not hand over all of the text")
            finally:
                os.close(r)

    def close(self) -> None:
        self.broken = True
        try:
            self._s.close()
        except OSError:
            pass
        with self._lock:
            if self._shm_cache:
                self._shm_cache[1].close()
                self._shm_cache = None
