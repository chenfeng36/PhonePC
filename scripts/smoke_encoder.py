"""Smoke test for the capture/encode pipeline: python scripts/smoke_encoder.py [seconds] [preset]"""
import asyncio
import struct
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from phonepc.ffmpeg import DEFAULT_FFMPEG, EncoderSession, preset  # noqa: E402
from phonepc.video import VideoFrame, split_annexb  # noqa: E402


def describe(data: bytes) -> str:
    """NAL types of an AVCC access unit, for eyeballing the bitstream layout."""
    types = []
    pos = 0
    while pos + 4 <= len(data):
        size = struct.unpack_from(">I", data, pos)[0]
        types.append(data[pos + 4] & 0x1F)
        pos += 4 + size
    return " ".join(map(str, types))


async def main(seconds: float, quality: str) -> None:
    session = EncoderSession(DEFAULT_FFMPEG, preset(quality, 2880, 1800))
    session.start()
    started = time.monotonic()
    try:
        fmt = await session.ready()
        print(f"ready after {time.monotonic() - started:.2f}s: {fmt.codec} {fmt.width}x{fmt.height} avcC={fmt.description.hex()}")
        n = keys = size = 0
        ages: list[float] = []
        first_ts = last_ts = None
        shown = 0
        deadline = time.monotonic() + seconds
        async for frame in session.frames():
            if time.monotonic() > deadline:
                break
            n += 1
            keys += frame.keyframe
            size += len(frame.data)
            ages.append(session.frame_age(frame))
            if first_ts is None:
                first_ts = frame.ts_us
            last_ts = frame.ts_us
            if shown < 6 or frame.keyframe and shown < 14:
                print(f"  frame {n}: key={frame.keyframe} ts={frame.ts_us / 1000:.1f}ms size={len(frame.data)} age={ages[-1] * 1000:.1f}ms nals=[{describe(frame.data)}]")
                shown += 1
        elapsed = seconds
        print(
            f"frames={n} keyframes={keys} span={(last_ts - first_ts) / 1e6:.2f}s "
            f"avg fps={n / elapsed:.1f} bitrate={size * 8 / elapsed / 1e6:.2f} Mbit/s"
        )
        ages.sort()
        print(f"pipeline age ms: min={ages[0] * 1000:.1f} median={ages[len(ages) // 2] * 1000:.1f} p95={ages[int(len(ages) * 0.95)] * 1000:.1f} max={ages[-1] * 1000:.1f}")
    finally:
        await session.stop()


if __name__ == "__main__":
    asyncio.run(main(float(sys.argv[1]) if len(sys.argv) > 1 else 5.0, sys.argv[2] if len(sys.argv) > 2 else "high"))
