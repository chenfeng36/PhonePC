"""Self test for the input module.

1. Static: the bytes handed to SendInput must contain what was asked for (an earlier version wrote
   the values outside the buffer and injected all-zero events without any error).
2. Live, harmless only, and only while nobody is typing or dragging: the pointer is moved, read
   back and put back; a reserved key number no program handles, and bare Ctrl, are pressed and the
   system's key state is read to prove they arrived. Nothing is typed into anything.

    python scripts/input_selftest.py [--static]
"""
import ctypes
import struct
import sys
import time
from ctypes import wintypes
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from phonepc import input_win  # noqa: E402

user32 = input_win.user32
kernel32 = ctypes.WinDLL("kernel32")
kernel32.GetTickCount.restype = wintypes.DWORD
VK_NONAME = 0xFC  # reserved: delivered as a key event, handled by nothing


class _LastInputInfo(ctypes.Structure):
    _fields_ = (("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD))


user32.GetLastInputInfo.argtypes = (ctypes.POINTER(_LastInputInfo),)
user32.GetLastInputInfo.restype = wintypes.BOOL
user32.GetAsyncKeyState.argtypes = (ctypes.c_int,)
user32.GetAsyncKeyState.restype = ctypes.c_short


def static() -> list[str]:
    # INPUT on x64 is 40 bytes: type, 4 bytes of padding, then the 32-byte union.
    # MOUSEINPUT = dx, dy, mouseData, dwFlags, time, 4 bytes of padding, dwExtraInfo.
    # KEYBDINPUT = wVk, wScan, dwFlags, time, 4 bytes of padding, dwExtraInfo.
    failures = []

    def mouse_fields(raw: bytes) -> tuple:
        return (
            struct.unpack_from("<I", raw)[0],
            struct.unpack_from("<iiIII", raw, 8),  # dx, dy, mouseData, dwFlags, time
            struct.unpack_from("<Q", raw, 32)[0],
        )

    def key_fields(raw: bytes) -> tuple:
        return (
            struct.unpack_from("<I", raw)[0],
            struct.unpack_from("<HHII", raw, 8),  # wVk, wScan, dwFlags, time
            struct.unpack_from("<Q", raw, 24)[0],
        )

    mouse = bytes(input_win._mouse(11, -22, input_win._MOVE | input_win._ABSOLUTE, 5))
    if len(mouse) != 40 or mouse_fields(mouse) != (0, (11, -22, 5, input_win._MOVE | input_win._ABSOLUTE, 0), input_win.MARK):
        failures.append(f"mouse event bytes are {mouse.hex()}")
    key = bytes(input_win._key(0x41, 0x1E, input_win._SCANCODE | input_win._KEYUP))
    flags = input_win._SCANCODE | input_win._KEYUP
    if len(key) != 40 or key_fields(key) != (1, (0x41, 0x1E, flags, 0), input_win.MARK):
        failures.append(f"key event bytes are {key.hex()}")
    wheel = bytes(input_win._mouse(0, 0, input_win._WHEEL, -120))
    if mouse_fields(wheel) != (0, (0, 0, 0xFFFFFF88, input_win._WHEEL, 0), input_win.MARK):
        failures.append(f"wheel event bytes are {wheel.hex()}")
    for size in (1, 100, 1080, 1800, 2880, 3840):
        off = [x for x in range(size) if input_win._normalise(x, size) * size // 65536 != x]
        if off:
            failures.append(f"normalised coordinate misses pixels for size {size}: {off[:5]}")
    numpad_scans = {1: 0x4F, 2: 0x50, 3: 0x51, 4: 0x4B, 5: 0x4C, 6: 0x4D, 7: 0x47, 8: 0x48, 9: 0x49}
    for number, scan in numpad_scans.items():
        actual = input_win._KEYS[f"Numpad{number}"][1]
        if actual != scan:
            failures.append(f"Numpad{number} scan is {actual:#x}, expected {scan:#x}")
    if input_win._KEYS["NumpadDecimal"] != (0x6E, 0x53, False):
        failures.append(f"NumpadDecimal mapping is {input_win._KEYS['NumpadDecimal']}")
    return failures


def held(vk: int) -> bool:
    return bool(user32.GetAsyncKeyState(vk) & 0x8000)


def anything_held() -> bool:
    # 0x03 and 0x05 report as held regardless
    return any(held(vk) for vk in range(1, 256) if vk not in (0x03, 0x05))


def wait_until_idle(timeout: float = 8.0) -> bool:
    """True once nothing was typed or moved for a moment and no key or button is down."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        info = _LastInputInfo(cbSize=ctypes.sizeof(_LastInputInfo))
        user32.GetLastInputInfo(ctypes.byref(info))
        idle = kernel32.GetTickCount() - info.dwTime
        if 400 <= idle < 0x80000000 and not anything_held():
            return True
        time.sleep(0.05)
    return False


def round_trip(vk: int, press, release) -> tuple[bool, bool, float]:
    """Press, wait only until the system reports it down, release at once. Returns seen-down, seen-up, ms held."""
    press()
    start = time.monotonic()
    while not held(vk) and time.monotonic() - start < 0.05:
        time.sleep(0.001)
    pressed = held(vk)
    release()
    while held(vk) and time.monotonic() - start < 0.1:
        time.sleep(0.001)
    return pressed, not held(vk), (time.monotonic() - start) * 1000


def live() -> list[str]:
    failures = []
    controller = input_win.InputController()
    input_win.enable_dpi_awareness()
    if not wait_until_idle():
        print("live checks: skipped, keyboard or mouse in use")
        return []
    try:
        down, up, ms = round_trip(VK_NONAME, lambda: controller._send([input_win._key(VK_NONAME, 0, 0)]), lambda: controller._send([input_win._key(VK_NONAME, 0, input_win._KEYUP)]))
        print(f"reserved key: down={down} up={up} held for {ms:.1f} ms")
        if not (down and up):
            failures.append("reserved key did not arrive")
        down, up, ms = round_trip(0xA2, lambda: controller.key("ControlLeft", True), controller.release_all)
        print(f"left ctrl:   down={down} up={up} held for {ms:.1f} ms")
        if not (down and up):
            failures.append("Ctrl did not arrive")
    finally:
        controller.release_all()

    original = controller.cursor_pos()
    left, top, width, height = controller.monitor
    print(f"pointer from {original}; monitor {left},{top} {width}x{height}; virtual screen {controller.virtual_screen}")
    points = [
        (left, top),
        (left + 1, top + 1),
        (left + width // 4, top + height // 4),
        (left + width // 2, top + height // 2),
        (left + width - 2, top + height // 2),
        (left + width - 1, top + height - 1),
        (left + width // 2, top + height - 1),
        (left + min(100, width - 1), top + max(0, height - 101)),
    ]
    try:
        for x, y in points:
            controller.move_to(x, y)
            landed = controller.cursor_pos()
            print(f"  {x},{y} -> {landed[0]},{landed[1]}  dx={landed[0] - x:+d} dy={landed[1] - y:+d}")
            if landed != (x, y):
                failures.append(f"pointer moved to {landed} instead of {(x, y)}")
    finally:
        controller.move_to(*original)
    time.sleep(0.05)
    back = controller.cursor_pos()
    print(f"  restored -> {back}")
    if back != original:
        failures.append(f"pointer was not put back ({back} instead of {original})")
    return failures


def main() -> int:
    failures = static()
    print("static checks:", "ok" if not failures else "FAILED")
    for failure in failures:
        print("  FAIL", failure)
    if failures:
        return 1  # never send anything live unless the bytes are right
    if "--static" not in sys.argv:
        failures = live()
        print("live checks:", "ok" if not failures else "FAILED")
        for failure in failures:
            print("  FAIL", failure)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
