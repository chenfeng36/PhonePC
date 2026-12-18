"""The USB link logic, exercised against a pretend adb: no phone or Android SDK needed.

    python scripts/test_usb.py
"""
import asyncio
import ctypes
import subprocess
import sys
import tempfile
from ctypes import wintypes
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from phonepc import adb  # noqa: E402

# Mimics just the two things the USB link asks adb for, and writes down every call it gets.
FAKE = """@echo off
setlocal
echo %* >> "%~dp0calls.log"
if not "%1"=="devices" goto reverse
type "%~dp0devices.txt"
exit /b 0
:reverse
if "%4"=="--list" type "%~dp0reverse.txt"
exit /b 0
"""

FAIL_REVERSE = """@echo off
if not "%1"=="devices" exit /b 1
type "%~dp0devices.txt"
"""


def process_alive(pid: int) -> bool:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        return False
    try:
        return kernel32.WaitForSingleObject(handle, 0) == 0x102  # WAIT_TIMEOUT
    finally:
        kernel32.CloseHandle(handle)


def fake(folder: Path, devices: str, forwarded: str) -> Path:
    (folder / "calls.log").write_text("", encoding="utf-8")
    (folder / "devices.txt").write_text(devices, encoding="utf-8")
    (folder / "reverse.txt").write_text(forwarded, encoding="utf-8")
    return folder / "adb.bat"


async def main() -> list[str]:
    failures = []
    with tempfile.TemporaryDirectory() as name:
        folder = Path(name)
        (folder / "adb.bat").write_text(FAKE.replace("\n", "\r\n"), encoding="ascii")

        def calls() -> list[str]:
            return [line.strip() for line in (folder / "calls.log").read_text(encoding="utf-8", errors="replace").splitlines() if line.strip()]

        two = "List of devices attached\r\nABC123\tdevice\r\nDEF456\tunauthorized\r\n\r\n"
        program = fake(folder, two, "UsbFfs tcp:8080 tcp:8080\r\n")
        found = await adb.devices(program)
        if found != {"ABC123": "device", "DEF456": "unauthorized"}:
            failures.append(f"devices read as {found}")
        result = await adb.tether(program, 8080)
        if result != ("ABC123", "") or any("tcp:8080 tcp:8080" in line for line in calls()):
            failures.append(f"already-forwarded port: {result}, calls {calls()}")

        program = fake(folder, two, "")  # the phone forwards nothing yet
        result = await adb.tether(program, 8080)
        if result != ("ABC123", "") or "-s ABC123 reverse tcp:8080 tcp:8080" not in calls():
            failures.append(f"port not forwarded: {result}, calls {calls()}")

        program = fake(folder, "List of devices attached\r\nDEF456\tunauthorized\r\n", "")
        result = await adb.tether(program, 8080)
        if result != (None, "unauthorized"):
            failures.append(f"unauthorized phone reported as {result}")

        program = fake(folder, "List of devices attached\r\nABC123\toffline\r\n", "")
        result = await adb.tether(program, 8080)
        if result != (None, ""):
            failures.append(f"offline phone reported as {result}")

        program = fake(folder, "* daemon not running; starting now at tcp:5037\r\n* daemon started successfully\r\nList of devices attached\r\n", "")
        result = await adb.tether(program, 8080)
        if result != (None, ""):
            failures.append(f"no phone reported as {result}")

        result = await adb.tether(folder / "missing.exe", 8080)
        if result != (None, ""):
            failures.append(f"missing adb reported as {result}")

        # A failing reverse command must not look like a working USB link.
        (folder / "devices.txt").write_text("List of devices attached\r\nABC123\tdevice\r\n", encoding="utf-8")
        failed_program = folder / "adb-fail.bat"
        failed_program.write_text(FAIL_REVERSE.replace("\n", "\r\n"), encoding="ascii")
        result = await adb.tether(failed_program, 8080)
        if result != (None, ""):
            failures.append(f"failed reverse reported as {result}")

        # A timed-out adb child must not be left behind.
        pid_file = folder / "adb-child.pid"
        sleeper = (
            "import os,pathlib,time; "
            f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding='ascii'); "
            "time.sleep(30)"
        )
        result = await adb.run(Path(sys.executable), "-c", sleeper, timeout=1.0)
        if result is not None:
            failures.append("timed-out adb run returned output")
        elif not pid_file.exists():
            failures.append("timed-out adb child did not start")
        else:
            pid = int(pid_file.read_text(encoding="ascii"))
            if process_alive(pid):
                failures.append(f"timed-out adb child {pid} still alive")
                subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)
    return failures


if __name__ == "__main__":
    problems = asyncio.run(main())
    for problem in problems:
        print("FAIL", problem)
    print("usb link:", "ok" if not problems else "FAILED")
    raise SystemExit(1 if problems else 0)
