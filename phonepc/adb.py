"""USB link: adb can make this PC reachable from a phone as "localhost" on the phone itself.

That address counts as secure to the phone's browser, so the low-latency player works without
installing a certificate, and the Windows firewall is not in the way either.
"""
from __future__ import annotations

import asyncio
import os
import shutil
import socket
import sys
from pathlib import Path

from .ffmpeg import subprocess_flags

READY = "device"  # adb's word for a phone that allows USB debugging from this PC


def find_adb() -> Path | None:
    """The Android SDK's adb, or else one on the PATH."""
    sdk = Path(os.environ.get("LOCALAPPDATA") or "") / "Android" / "Sdk" / "platform-tools" / ("adb.exe" if sys.platform == "win32" else "adb")
    if sdk.is_file():
        return sdk
    return shutil.which("adb") and Path(shutil.which("adb"))


def server_running() -> bool:
    """Whether adb's background service is already up. It starts on demand and then stays."""
    port = int(os.environ.get("ANDROID_ADB_SERVER_PORT") or 5037)
    try:
        # create_connection waits for the handshake; connect_ex on a socket with a timeout
        # returns WSAEWOULDBLOCK on Windows even when the server is running
        with socket.create_connection(("127.0.0.1", port), timeout=0.3):
            return True
    except OSError:
        return False


async def run(adb: Path, *args: str, timeout: float = 5.0) -> str | None:
    """adb's output, or None when it could not be asked, timed out or failed."""
    process: asyncio.subprocess.Process | None = None
    try:
        process = await asyncio.create_subprocess_exec(
            str(adb), *args,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            creationflags=subprocess_flags(),
        )
        output, _ = await asyncio.wait_for(process.communicate(), timeout)
    except asyncio.TimeoutError:
        if process is not None:
            await _stop_process(process)
        return None
    except asyncio.CancelledError:
        if process is not None:
            await _stop_process(process)
        raise
    except (OSError, ValueError):
        if process is not None:
            await _stop_process(process)
        return None
    if process.returncode != 0:
        return None
    return output.decode("utf-8", "replace")


async def _stop_process(process: asyncio.subprocess.Process) -> None:
    """Make sure a timed-out or cancelled adb child does not stay alive as an orphan."""
    if process.returncode is None:
        try:
            process.kill()
        except ProcessLookupError:
            pass
    try:
        await process.wait()
    except (OSError, ProcessLookupError):
        pass


async def devices(adb: Path) -> dict[str, str]:
    """Connected phones by serial number, with the state adb reports for each."""
    output = await run(adb, "devices") or ""
    found = {}
    for line in output.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] in ("device", "unauthorized", "offline", "recovery"):
            found[parts[0]] = parts[1]
    return found


async def tether(adb: Path, port: int) -> tuple[str | None, str]:
    """Make this PC's port answer on the phone's own localhost.

    Returns the phone's serial number once the link is up, and a note: "unauthorized" when a phone
    is plugged in but has not allowed USB debugging from this PC, "" otherwise.
    """
    phones = await devices(adb)
    ready = [serial for serial, state in phones.items() if state == READY]
    if not ready:
        return None, "unauthorized" if "unauthorized" in phones.values() else ""
    serial = ready[0]
    if (await run(adb, "-s", serial, "reverse", "--list") or "").find(f"tcp:{port} tcp:{port}") >= 0:
        return serial, ""  # the phone already forwards this port to us
    if await run(adb, "-s", serial, "reverse", f"tcp:{port}", f"tcp:{port}") is None:
        return None, ""
    return serial, ""
