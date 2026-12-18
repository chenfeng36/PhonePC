"""Synchronous input-controller regressions that never call SendInput directly.

    python scripts/test_input_controller.py
"""
from __future__ import annotations

import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from phonepc import input_win as iw  # noqa: E402


def new_controller() -> tuple[iw.InputController, list]:
    c = iw.InputController.__new__(iw.InputController)
    c.dry_run = False
    c.events = 0
    c._held = set()
    c._lock = threading.RLock()
    c._click_gen = {name: 0 for name in iw._BUTTONS}
    c._clicks = ThreadPoolExecutor(max_workers=1, thread_name_prefix="phonepc-test-click")
    sent: list = []
    c._send = lambda events: sent.extend(events)
    return c, sent


def test_chord_keeps_sticky_modifier() -> list[str]:
    failures = []
    c, sent = new_controller()
    c._held.add(("key", "ControlLeft"))
    try:
        if not c.chord("ctrl+c"):
            failures.append("chord ctrl+c was rejected")
        vks = [event.data.ki.wVk for event in sent]
        if vks != [0x43, 0x43]:
            failures.append(f"sticky Ctrl was lifted by chord: sent {vks}")
        if ("key", "ControlLeft") not in c._held:
            failures.append("sticky modifier disappeared from _held")
    finally:
        c._clicks.shutdown(wait=True)
    return failures


def wait_until(predicate, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.002)
    return predicate()


def test_click_does_not_release_a_new_drag() -> list[str]:
    failures = []
    c, sent = new_controller()
    left_down, left_up = iw._BUTTONS["left"]
    try:
        c.click("left", hold=0.12)
        if not wait_until(lambda: ("button", "left") in c._held):
            failures.append("click worker never pressed the button")
            return failures
        c.button("left", True)  # the user starts a drag while the click's 120 ms hold is still running
        time.sleep(0.18)  # long enough for the old click's delayed release to have fired
        c.button("left", False)
        time.sleep(0.02)
        flags = [event.data.mi.dwFlags for event in sent]
        if flags != [left_down, left_down, left_up]:
            failures.append(f"old click released the new drag: flags {flags}")
    finally:
        c._clicks.shutdown(wait=True)
    return failures


def main() -> int:
    failures = test_chord_keeps_sticky_modifier()
    failures += test_click_does_not_release_a_new_drag()
    for failure in failures:
        print("FAIL", failure)
    print("input controller:", "ok" if not failures else "FAILED")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
