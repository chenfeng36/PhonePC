"""Mouse and keyboard injection on Windows through SendInput."""
from __future__ import annotations

import ctypes
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from ctypes import wintypes

if sys.platform != "win32":  # pragma: no cover
    raise OSError("phonepc.input_win only runs on Windows")

user32 = ctypes.WinDLL("user32", use_last_error=True)

ULONG_PTR = ctypes.c_size_t
WHEEL_DELTA = 120
# dwExtraInfo carried by every event we inject, so hooks can tell ours from physical input
MARK = 0x50686F6E65

_INPUT_MOUSE, _INPUT_KEYBOARD = 0, 1
_MOVE, _ABSOLUTE, _VIRTUALDESK = 0x0001, 0x8000, 0x4000
_BUTTONS = {  # name: (down flag, up flag)
    "left": (0x0002, 0x0004),
    "right": (0x0008, 0x0010),
    "middle": (0x0020, 0x0040),
    "x1": (0x0080, 0x0100),
    "x2": (0x0080, 0x0100),
}
_XBUTTON_DATA = {"x1": 0x0001, "x2": 0x0002}
_WHEEL, _HWHEEL = 0x0800, 0x01000
_EXTENDED, _KEYUP, _UNICODE, _SCANCODE = 0x0001, 0x0002, 0x0004, 0x0008


class _MouseInput(ctypes.Structure):
    _fields_ = (
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    )


class _KeybdInput(ctypes.Structure):
    _fields_ = (
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    )


class _InputUnion(ctypes.Union):
    _fields_ = (("mi", _MouseInput), ("ki", _KeybdInput))


class _Input(ctypes.Structure):
    # No anonymous fields here: nesting anonymous unions made assignments land outside the buffer,
    # so every injected event was silently all zeros.
    _fields_ = (("type", wintypes.DWORD), ("data", _InputUnion))


class _Point(ctypes.Structure):
    _fields_ = (("x", wintypes.LONG), ("y", wintypes.LONG))


class _Rect(ctypes.Structure):
    _fields_ = tuple((name, wintypes.LONG) for name in ("left", "top", "right", "bottom"))


class _MonitorInfo(ctypes.Structure):
    _fields_ = (
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", _Rect),
        ("rcWork", _Rect),
        ("dwFlags", wintypes.DWORD),
    )


user32.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(_Input), ctypes.c_int)
user32.SendInput.restype = wintypes.UINT
user32.GetCursorPos.argtypes = (ctypes.POINTER(_Point),)
user32.MonitorFromPoint.argtypes = (_Point, wintypes.DWORD)
user32.MonitorFromPoint.restype = wintypes.HMONITOR
user32.GetMonitorInfoW.argtypes = (wintypes.HMONITOR, ctypes.POINTER(_MonitorInfo))
user32.GetMonitorInfoW.restype = wintypes.BOOL


class InputBlocked(RuntimeError):
    """Windows refused the input, usually because the foreground window runs elevated."""


def enable_dpi_awareness() -> None:
    """Work in physical pixels; an unaware process would see a 200% display at half size."""
    try:
        user32.SetProcessDpiAwarenessContext.argtypes = (ctypes.c_void_p,)
        user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # PER_MONITOR_AWARE_V2
    except AttributeError:
        try:
            ctypes.WinDLL("shcore").SetProcessDpiAwareness(2)
        except (AttributeError, OSError):
            user32.SetProcessDPIAware()


def primary_monitor() -> tuple[int, int, int, int]:
    """Left, top, width and height of the primary monitor in physical pixels."""
    info = _MonitorInfo(cbSize=ctypes.sizeof(_MonitorInfo))
    handle = user32.MonitorFromPoint(_Point(0, 0), 1)  # MONITOR_DEFAULTTOPRIMARY
    if handle and user32.GetMonitorInfoW(handle, ctypes.byref(info)):
        return info.rcMonitor.left, info.rcMonitor.top, info.rcMonitor.right - info.rcMonitor.left, info.rcMonitor.bottom - info.rcMonitor.top
    return 0, 0, user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)


# event.code (KeyboardEvent.code) -> (virtual key, scan code, extended)
_KEYS: dict[str, tuple[int, int, bool]] = {
    "Escape": (0x1B, 0x01, False),
    "Backspace": (0x08, 0x0E, False),
    "Tab": (0x09, 0x0F, False),
    "Enter": (0x0D, 0x1C, False),
    "Space": (0x20, 0x39, False),
    "Minus": (0xBD, 0x0C, False),
    "Equal": (0xBB, 0x0D, False),
    "BracketLeft": (0xDB, 0x1A, False),
    "BracketRight": (0xDD, 0x1B, False),
    "Backslash": (0xDC, 0x2B, False),
    "Semicolon": (0xBA, 0x27, False),
    "Quote": (0xDE, 0x28, False),
    "Backquote": (0xC0, 0x29, False),
    "Comma": (0xBC, 0x33, False),
    "Period": (0xBE, 0x34, False),
    "Slash": (0xBF, 0x35, False),
    "ControlLeft": (0xA2, 0x1D, False),
    "ControlRight": (0xA3, 0x1D, True),
    "AltLeft": (0xA4, 0x38, False),
    "AltRight": (0xA5, 0x38, True),
    "ShiftLeft": (0xA0, 0x2A, False),
    "ShiftRight": (0xA1, 0x36, False),
    "OSLeft": (0x5B, 0x5B, True),  # the Windows key
    "OSRight": (0x5C, 0x5C, True),
    "ContextMenu": (0x5D, 0x5D, True),
    "CapsLock": (0x14, 0x3A, False),
    "NumLock": (0x90, 0x45, True),
    "ScrollLock": (0x91, 0x46, False),
    "PrintScreen": (0x2C, 0xB7, True),
    "Pause": (0x13, 0xC5, True),
    "Insert": (0x2D, 0x52, True),
    "Delete": (0x2E, 0x53, True),
    "Home": (0x24, 0x47, True),
    "End": (0x23, 0x4F, True),
    "PageUp": (0x21, 0x49, True),
    "PageDown": (0x22, 0x51, True),
    "ArrowUp": (0x26, 0x48, True),
    "ArrowDown": (0x28, 0x50, True),
    "ArrowLeft": (0x25, 0x4B, True),
    "ArrowRight": (0x27, 0x4D, True),
    "NumpadEnter": (0x0D, 0x1C, True),
    "NumpadAdd": (0x6B, 0x4E, False),
    "NumpadSubtract": (0x6D, 0x4A, False),
    "NumpadMultiply": (0x6A, 0x37, False),
    "NumpadDecimal": (0x6E, 0x53, False),  # non-extended 0x53 is Decimal; extended is Delete
}
for _i, _ch in enumerate("QWERTYUIOP"):
    _KEYS[f"Key{_ch}"] = (ord(_ch), 0x10 + _i, False)
for _i, _ch in enumerate("ASDFGHJKL"):
    _KEYS[f"Key{_ch}"] = (ord(_ch), 0x1E + _i, False)
for _i, _ch in enumerate("ZXCVBNM"):
    _KEYS[f"Key{_ch}"] = (ord(_ch), 0x2C + _i, False)
for _i, _ch in enumerate("1234567890"):
    _KEYS[f"Digit{_ch}"] = (ord(_ch), 0x02 + _i, False)
for _i in range(1, 10):
    _KEYS[f"Numpad{_i}"] = (0x60 + _i, (0x4F, 0x50, 0x51, 0x4B, 0x4C, 0x4D, 0x47, 0x48, 0x49)[_i - 1], False)
_KEYS["Numpad0"] = (0x60, 0x52, False)
for _i, _scan in enumerate((0x3B, 0x3C, 0x3D, 0x3E, 0x3F, 0x40, 0x41, 0x42, 0x43, 0x44, 0x57, 0x58), start=1):
    _KEYS[f"F{_i}"] = (0x6F + _i, _scan, False)
for _i, _scan in enumerate((0x64, 0x65, 0x66, 0x67, 0x68, 0x69, 0x6A, 0x6B, 0x6C, 0x6D, 0x6E, 0x76), start=13):
    _KEYS[f"F{_i}"] = (0x6F + _i, _scan, False)

_MODIFIERS = {
    "ctrl": "ControlLeft", "control": "ControlLeft",
    "alt": "AltLeft", "option": "AltLeft",
    "shift": "ShiftLeft",
    "win": "OSLeft", "meta": "OSLeft", "super": "OSLeft", "cmd": "OSLeft",
}
_ALIASES = {
    "esc": "Escape", "escape": "Escape", "enter": "Enter", "return": "Enter",
    "tab": "Tab", "space": "Space", "backspace": "Backspace",
    "del": "Delete", "delete": "Delete", "ins": "Insert", "insert": "Insert",
    "home": "Home", "end": "End", "pgup": "PageUp", "pageup": "PageUp",
    "pgdn": "PageDown", "pagedown": "PageDown",
    "up": "ArrowUp", "down": "ArrowDown", "left": "ArrowLeft", "right": "ArrowRight",
    "menu": "ContextMenu", "apps": "ContextMenu", "windows": "OSLeft",
}
_FUNCTION_KEY = re.compile(r"f(\d{1,2})")


def key_code(name: str) -> str | None:
    """Map a friendly key name ("esc", "c", "f5", "ArrowUp") to its event.code, or None."""
    low = name.strip().lower()
    if low in _MODIFIERS:
        return _MODIFIERS[low]
    if low in _ALIASES:
        return _ALIASES[low]
    if name.strip() in _KEYS:
        return name.strip()
    if len(low) == 1 and low.isascii() and low.isalpha():
        return "Key" + low.upper()
    if len(low) == 1 and low.isdigit():
        return "Digit" + low
    function = _FUNCTION_KEY.fullmatch(low)
    if function and f"F{int(function[1])}" in _KEYS:
        return f"F{int(function[1])}"
    return None


def _mouse(dx: int, dy: int, flags: int, data: int = 0) -> _Input:
    event = _Input()
    event.type = _INPUT_MOUSE
    event.data.mi = _MouseInput(dx, dy, data & 0xFFFFFFFF, flags, 0, MARK)
    return event


def _key(vk: int, scan: int, flags: int) -> _Input:
    event = _Input()
    event.type = _INPUT_KEYBOARD
    event.data.ki = _KeybdInput(vk, scan, flags, 0, MARK)
    return event


def _normalise(offset: int, size: int) -> int:
    """Normalised coordinate that lands on this exact pixel.

    Windows maps a normalised coordinate n back to n * size // 65536, so take the smallest n that
    reaches the pixel; rounding would sometimes land one pixel short.
    """
    return min(65535, -(-offset * 65536 // size))


class InputController:
    """Injects mouse and keyboard events and never leaves a button or key held by mistake."""

    def __init__(self, dry_run: bool = False) -> None:
        enable_dpi_awareness()
        self.dry_run = dry_run
        self.monitor = primary_monitor()
        self.events = 0
        self._held: set[tuple[str, str]] = set()
        self._lock = threading.RLock()  # serializes SendInput with state changes from the click worker
        # Any explicit button event or release_all invalidates clicks already queued for that button.
        self._click_gen = {name: 0 for name in _BUTTONS}
        self._clicks = ThreadPoolExecutor(max_workers=1, thread_name_prefix="phonepc-click")

    @property
    def virtual_screen(self) -> tuple[int, int, int, int]:
        return tuple(user32.GetSystemMetrics(i) for i in (76, 77, 78, 79))  # X, Y, width, height

    def cursor_pos(self) -> tuple[int, int]:
        point = _Point()
        user32.GetCursorPos(ctypes.byref(point))
        return point.x, point.y

    def refresh_monitor(self) -> None:
        """Re-read the primary monitor; its size and position change when the display setup does."""
        self.monitor = primary_monitor()

    def _send(self, events: list[_Input]) -> None:
        if not events:
            return
        with self._lock:
            if self.dry_run:
                self.events += len(events)
                return
            sent = user32.SendInput(len(events), (_Input * len(events))(*events), ctypes.sizeof(_Input))
            self.events += sent
            if sent != len(events):
                raise InputBlocked

    # ---- mouse

    def move_to(self, x: int, y: int) -> None:
        """Absolute move in virtual-desktop pixels."""
        left, top, width, height = self.virtual_screen
        self._send([_mouse(_normalise(x - left, width), _normalise(y - top, height), _MOVE | _ABSOLUTE | _VIRTUALDESK)])

    def move_by(self, dx: float, dy: float) -> None:
        """Trackpad-style relative move; absolute under the hood so pointer ballistics cannot skew it."""
        with self._lock:
            left, top, width, height = self.monitor
            x, y = self.cursor_pos()
            self.move_to(
                min(max(round(x + dx), left), left + width - 1),
                min(max(round(y + dy), top), top + height - 1),
            )

    def _button(self, name: str, down: bool) -> None:
        flags = _BUTTONS[name][0 if down else 1]
        self._send([_mouse(0, 0, flags, _XBUTTON_DATA.get(name, 0))])

    def button(self, name: str, down: bool) -> None:
        if name not in _BUTTONS:
            return
        with self._lock:
            self._click_gen[name] += 1  # an explicit press/release takes ownership from a pending click
            self._button(name, down)
            if down:
                self._held.add(("button", name))
            else:
                self._held.discard(("button", name))

    def click(self, name: str, hold: float = 0.05) -> None:
        """Press and release on a worker thread so the event loop never sleeps for the hold."""
        if name not in _BUTTONS:
            return
        with self._lock:
            generation = self._click_gen[name]
        self._clicks.submit(self._click, name, hold, generation)

    def _click(self, name: str, hold: float, generation: int) -> None:
        try:
            with self._lock:
                if generation != self._click_gen[name]:
                    return
                self._button(name, True)
                self._held.add(("button", name))
            time.sleep(hold)
            with self._lock:
                if generation != self._click_gen[name]:
                    return  # an explicit button event or release_all took over the button
                self._button(name, False)
                self._held.discard(("button", name))
        except InputBlocked:
            pass  # a failed release stays in _held, so a later release_all can retry it

    def wheel(self, dx: float, dy: float) -> None:
        """Scroll by fractions of a wheel notch; positive dy scrolls up."""
        events = []
        if dy:
            events.append(_mouse(0, 0, _WHEEL, round(dy)))
        if dx:
            events.append(_mouse(0, 0, _HWHEEL, round(dx)))
        with self._lock:
            self._send(events)

    # ---- keyboard

    def key(self, code: str, down: bool) -> None:
        if code not in _KEYS:
            return
        with self._lock:
            self._send(self._key_events(code, down))
            if down:
                self._held.add(("key", code))
            else:
                self._held.discard(("key", code))

    def chord(self, spec: str) -> bool:
        """Press a "ctrl+shift+s"-style combination; returns False for unknown key names."""
        codes = [key_code(part) for part in spec.split("+")]
        if None in codes or codes[-1] not in _KEYS:
            return False
        with self._lock:
            # A sticky modifier (keydown without keyup) must survive a chord such as Ctrl+C.
            held_codes = {name for kind, name in self._held if kind == "key"}
            press = [code for code in codes if code not in held_codes]
            events = [self._key_events(code, True)[0] for code in press]
            events += [self._key_events(code, False)[0] for code in reversed(press)]
            self._send(events)
        return True

    @staticmethod
    def _key_events(code: str, down: bool) -> list[_Input]:
        vk, scan, extended = _KEYS[code]
        return [_key(vk, scan, _SCANCODE | (_EXTENDED if extended else 0) | (0 if down else _KEYUP))]

    def type_text(self, text: str) -> None:
        """Type committed text as Unicode characters; the phone's IME has already done the composing."""
        with self._lock:
            raw = text.encode("utf-16-le")
            events = []
            for i in range(0, len(raw), 2):
                unit = raw[i] | raw[i + 1] << 8
                events += [_key(0, unit, _UNICODE), _key(0, unit, _UNICODE | _KEYUP)]
            for start in range(0, len(events), 512):
                self._send(events[start : start + 512])

    def release_all(self) -> None:
        """Let go of everything this controller pressed, e.g. when the phone disconnects mid-drag."""
        with self._lock:
            for name in self._click_gen:
                self._click_gen[name] += 1  # cancel pending clicks; they must not press after this up
            held, self._held = self._held, set()
            events = []
            for kind, name in held:
                if kind == "button":
                    events.append(_mouse(0, 0, _BUTTONS[name][1], _XBUTTON_DATA.get(name, 0)))
            for kind, name in reversed([item for item in held if item[0] == "key"]):
                events += self._key_events(name, False)
            if events:
                try:
                    self._send(events)
                except InputBlocked:
                    # A higher-privilege window owns the input. Keep the state so a later release_all retries.
                    self._held.update(held)
