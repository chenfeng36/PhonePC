"""Checks the browser's MP4 writer against something that is not a browser.

Records a couple of seconds of the real screen stream, has Node wrap it with web/static/mp4.js the
way the player does, then makes FFmpeg decode the result. Every recorded frame must come back.

    python scripts/test_mp4.py
"""
import asyncio
import base64
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from phonepc import input_win  # noqa: E402
from phonepc.ffmpeg import DEFAULT_FFMPEG, EncoderSession, preset  # noqa: E402
from phonepc.video import VideoFrame  # noqa: E402

MUX = r"""
import { readFileSync, writeFileSync } from "node:fs";
const { initSegment, mediaSegment } = await import(process.argv[1]);
const dir = process.argv[2];
const index = JSON.parse(readFileSync(`${dir}/frames.json`, "utf8"));
const raw = readFileSync(`${dir}/frames.bin`);
const avcC = Uint8Array.from(atob(readFileSync(`${dir}/description.b64`, "utf8")), (c) => c.charCodeAt(0));
const TIMESCALE = 90000;
const frames = index.frames.map(([key, timestamp, offset, length]) => ({ key, timestamp, data: raw.subarray(offset, offset + length) }));
const parts = [initSegment(index.width, index.height, avcC, TIMESCALE)];
let cursor = 0;
const emit = (frame, durationUs) => {
  const duration = Math.max(1, Math.round((durationUs * TIMESCALE) / 1e6));
  parts.push(mediaSegment(parts.length, { time: cursor, duration, key: frame.key, data: frame.data }));
  cursor += duration;
};
// as in the player: a frame lasts until the next one shows up, within limits
for (let i = 0; i < frames.length - 1; i += 1) emit(frames[i], Math.min(Math.max(frames[i + 1].timestamp - frames[i].timestamp, 1000), 500000));
emit(frames[frames.length - 1], 17000);
writeFileSync(`${dir}/out.mp4`, Buffer.concat(parts.map((part) => Buffer.from(part))));
"""


async def record(folder: Path, count: int = 90) -> None:
    _, _, width, height = input_win.primary_monitor()
    session = EncoderSession(DEFAULT_FFMPEG, preset("high", width, height))
    session.start()
    try:
        fmt = await session.ready()
        frames, raw = [], bytearray()
        async for frame in session.frames():
            if isinstance(frame, VideoFrame):
                frames.append([int(frame.keyframe), frame.ts_us, len(raw), len(frame.data)])
                raw += frame.data
                if len(frames) >= count:
                    break
    finally:
        await session.stop()
    (folder / "description.b64").write_text(base64.b64encode(fmt.description).decode())
    (folder / "frames.json").write_text(json.dumps({"width": session.settings.width, "height": session.settings.height, "frames": frames}))
    (folder / "frames.bin").write_bytes(raw)


FRAMES = 90


def main() -> int:
    with tempfile.TemporaryDirectory() as name:
        folder = Path(name)
        asyncio.run(record(folder, FRAMES))
        subprocess.run(
            ["node", "--input-type=module", "-e", MUX, (ROOT / "web" / "static" / "mp4.js").as_uri(), str(folder)],
            check=True,
        )
        decoded = subprocess.run(
            [str(DEFAULT_FFMPEG), "-hide_banner", "-v", "error", "-stats", "-i", str(folder / "out.mp4"), "-f", "null", "-"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
    report = (re.findall(r"frame=\s*(\d+)", decoded.stderr) or ["0"])[-1]
    clean = decoded.returncode == 0 and "error" not in decoded.stderr.lower()
    if not clean or int(report) != FRAMES:
        print(f"mp4 writer: FAILED, FFmpeg decoded {report} of {FRAMES} frames")
        print(decoded.stderr.strip()[-600:])
        return 1
    print(f"mp4 writer: ok (FFmpeg decoded all {FRAMES} frames without complaint)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
