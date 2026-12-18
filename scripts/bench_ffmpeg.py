"""Measure wall time, CPU time and frame rate of an FFmpeg command line.

Usage: python scripts/bench_ffmpeg.py <ffmpeg args...>   (include -t <seconds> yourself)
"""
import ctypes
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FFMPEG = str(ROOT / "tools" / "ffmpeg" / "ffmpeg.exe")

kernel32 = ctypes.windll.kernel32


class _FT(ctypes.Structure):
    _fields_ = [("lo", wintypes.DWORD), ("hi", wintypes.DWORD)]


def _ft_seconds(ft):
    return ((ft.hi << 32) | ft.lo) / 1e7


def cpu_seconds(proc):
    c, e, k, u = _FT(), _FT(), _FT(), _FT()
    kernel32.GetProcessTimes(int(proc._handle), ctypes.byref(c), ctypes.byref(e), ctypes.byref(k), ctypes.byref(u))
    return _ft_seconds(k) + _ft_seconds(u)


def main():
    args = [FFMPEG, "-hide_banner", "-loglevel", "quiet", "-nostats", "-progress", "pipe:2", *sys.argv[1:]]
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    progress = {}

    def reader():
        for raw in proc.stderr:
            line = raw.strip()
            if "=" in line:
                k, _, v = line.partition("=")
                progress[k] = v

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    start = time.perf_counter()
    rc = proc.wait()
    wall = time.perf_counter() - start
    t.join(timeout=2)
    cpu = cpu_seconds(proc)
    def num(key):
        try:
            return int(progress.get(key, "0"))
        except ValueError:
            return 0

    frames = num("frame")
    out_us = num("out_time_us")
    fps = frames / wall if wall else 0
    print(
        f"rc={rc} wall={wall:.2f}s cpu={cpu:.2f}s ({cpu / wall * 100 if wall else 0:.0f}% of one core) "
        f"frames={frames} fps={fps:.1f} stream={out_us / 1e6:.2f}s"
    )


if __name__ == "__main__":
    main()
