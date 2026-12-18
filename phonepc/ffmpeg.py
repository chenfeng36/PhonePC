"""Running FFmpeg as the screen capture and hardware encoder."""
from __future__ import annotations

import asyncio
import subprocess
import sys
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import AsyncIterator

from .video import FlvDemuxer, H264Stream, StreamFormatError, VideoFormat, VideoFrame

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_FFMPEG = ROOT / "tools" / "ffmpeg" / "ffmpeg.exe"
# Tried in this order: the three hardware encoders Windows machines ship with, then x264, which
# always works and only costs CPU.
ENCODERS = ("h264_amf", "h264_nvenc", "h264_qsv", "libx264")
FRAME_QUEUE_SIZE = 32  # ~0.27 s at 120 fps; reading pauses once this much is buffered


class EncoderError(RuntimeError):
    """FFmpeg could not be started or stopped producing a usable stream."""


def scaled_size(src_w: int, src_h: int, target_w: int) -> tuple[int, int]:
    """Largest even size no wider than target_w that keeps the source aspect ratio."""
    if not target_w or target_w >= src_w:
        return src_w, src_h
    return target_w, max(2, round(src_h * target_w / src_w / 2) * 2)


@dataclass(slots=True)
class EncoderSettings:
    """One capture/encode configuration; the preset name only picks the defaults."""

    width: int
    height: int
    fps: int
    qp_i: int = 18
    qp_p: int = 20
    gop: int = 60
    monitor: int = 0
    # the phone draws its own pointer from a coordinate stream; a captured cursor would only
    # arrive with the video frames, tens of milliseconds behind the finger
    cursor: bool = False
    encoder: str = "h264_amf"  # one of ENCODERS; picked once per machine, see pick_encoder

    @property
    def key(self) -> tuple:
        return (self.width, self.height, self.fps, self.qp_i, self.qp_p, self.gop, self.monitor, self.cursor, self.encoder)

    def command(self, ffmpeg: Path) -> list[str]:
        capture = f"gfxcapture=monitor_idx={self.monitor}:max_framerate={self.fps}:capture_cursor={int(self.cursor)}"
        if (self.width, self.height) != (0, 0):
            capture += f":width={self.width}:height={self.height}:resize_mode=scale:scale_mode=bicubic"
        return [
            str(ffmpeg), "-hide_banner", "-loglevel", "error", "-nostdin",
            "-f", "lavfi", "-i", capture,
            "-an",
            # capture, scaling and encoding all stay on the GPU; only the compressed
            # bitstream crosses to the CPU
            *encoder_args(self.encoder, self),
            "-max_b_frames", "0",
            "-g", str(self.gop),
            "-fps_mode", "passthrough",  # keep capture timestamps instead of duplicating frames
            "-f", "flv", "-flush_packets", "1",
            "pipe:1",
        ]


def encoder_args(name: str, settings: EncoderSettings) -> list[str]:
    """Latency-first options for one encoder; every vendor spells the same ideas differently."""
    if name == "h264_nvenc":
        return [
            "-c:v", "h264_nvenc",
            "-preset", "p1",  # the fastest preset
            "-tune", "ull",  # ultra low latency: no lookahead and no B-frames
            "-zerolatency", "1",
            "-rc", "constqp",  # constant quality: a still desktop costs almost nothing
            "-qp", str(settings.qp_p),
            "-profile:v", "high",
            "-async_depth", "1",
            "-forced-idr", "1",
        ]
    if name == "h264_qsv":
        return [
            "-c:v", "h264_qsv",
            "-preset", "veryfast",
            "-global_quality", str(settings.qp_i),
            "-look_ahead", "0",
            "-profile:v", "high",
            "-async_depth", "1",
            "-forced_idr", "1",
        ]
    if name == "libx264":
        return [
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-tune", "zerolatency",
            "-crf", str(settings.qp_i + 4),
            "-profile:v", "high",
        ]
    return [
        "-c:v", "h264_amf",
        "-usage", "lowlatency",  # no lookahead and no B-frames
        "-latency", "1",
        "-quality", "balanced",
        "-profile:v", "high",
        "-rc", "cqp",  # constant quality: a still desktop costs almost nothing
        "-qp_i", str(settings.qp_i),
        "-qp_p", str(settings.qp_p),
        "-async_depth", "1",  # larger values make the encoder wait for more input
        "-forced_idr", "1",
    ]


def probe_encoder(ffmpeg: Path, name: str) -> bool:
    """True when this machine can really start that encoder; being built in is not enough."""
    command = [
        str(ffmpeg), "-hide_banner", "-loglevel", "error", "-nostdin",
        "-f", "lavfi", "-i", "nullsrc=s=320x240:d=0.2",
        *encoder_args(name, EncoderSettings(320, 240, 30, 18, 20, 30, encoder=name)),
        "-f", "null", "-",
    ]
    try:
        done = subprocess.run(command, capture_output=True, timeout=20, creationflags=subprocess_flags())
    except (OSError, subprocess.TimeoutExpired):
        return False
    return done.returncode == 0


_PROBED: dict[str, str | None] = {}


def pick_encoder(ffmpeg: Path) -> str | None:
    """The first encoder this machine can start, or None when there is none. Probing runs once."""
    key = str(ffmpeg)
    if key not in _PROBED:
        _PROBED[key] = next((name for name in ENCODERS if probe_encoder(ffmpeg, name)), None)
    return _PROBED[key]


def preset(name: str, src_w: int, src_h: int, ffmpeg: Path = DEFAULT_FFMPEG, encoder: str = "") -> EncoderSettings:
    """Settings for a named quality preset on a src_w x src_h monitor."""
    chosen = encoder or pick_encoder(ffmpeg)
    if chosen is None:
        raise EncoderError("这台电脑上找不到可用的 H.264 编码器")
    if name == "smooth":
        return EncoderSettings(*scaled_size(src_w, src_h, 1280), 30, 20, 22, 30, encoder=chosen)
    if name == "native":
        return EncoderSettings(0, 0, 120, 18, 20, 120, encoder=chosen)
    return EncoderSettings(*scaled_size(src_w, src_h, 1920), 120, 18, 20, 120, encoder=chosen)


class EncoderSession:
    """One FFmpeg process streaming the screen to a single viewer.

    The queue is bounded so a stalled viewer applies backpressure to FFmpeg instead of growing
    memory without limit; the consumer still decides which queued frames are too old to send.
    """

    def __init__(self, ffmpeg: Path, settings: EncoderSettings) -> None:
        self.settings = settings
        self.format: VideoFormat | None = None
        self.frames_total = 0
        self.bytes_total = 0
        self.keyframes = 0
        # time.monotonic() minus frame timestamp, floored over the session: zero pipeline delay
        self.clock_offset: float | None = None
        self._ffmpeg = ffmpeg
        self._proc: asyncio.subprocess.Process | None = None
        self._pump_task: asyncio.Task | None = None
        self._stderr_task: asyncio.Task | None = None
        self._queue: asyncio.Queue[VideoFrame | None] = asyncio.Queue(maxsize=FRAME_QUEUE_SIZE)
        self._ended = False
        self._stderr: deque[str] = deque(maxlen=12)
        self._ready: asyncio.Future[VideoFormat] = asyncio.get_running_loop().create_future()

    def start(self) -> None:
        self._pump_task = asyncio.create_task(self._pump())

    async def ready(self, timeout: float = 10.0) -> VideoFormat:
        """Wait for the decoder format, which arrives together with the first IDR frame."""
        try:
            return await asyncio.wait_for(asyncio.shield(self._ready), timeout)
        except asyncio.TimeoutError:
            await self.stop()
            raise EncoderError("FFmpeg produced no frames in time: " + " ".join(self._stderr)[-400:])

    async def frames(self) -> AsyncIterator[VideoFrame]:
        while True:
            frame = await self._queue.get()
            if frame is None:
                return
            yield frame

    def frame_age(self, frame: VideoFrame) -> float:
        """Seconds this frame has spent in capture, encoding, muxing and our queue."""
        if self.clock_offset is None:
            return 0.0
        return time.monotonic() - frame.ts_us / 1e6 - self.clock_offset

    @property
    def queued(self) -> int:
        """Frames still waiting behind this one; more than zero means the viewer is behind."""
        return self._queue.qsize()

    def wall_origin(self) -> float:
        """UNIX time of capture timestamp 0; undefined until the first frame has arrived."""
        return time.time() - time.monotonic() + (self.clock_offset or 0.0)

    async def stop(self) -> None:
        tasks = [t for t in (self._pump_task, self._stderr_task) if t is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._pump_task = self._stderr_task = None
        if self._proc is not None:
            if self._proc.returncode is None:
                self._proc.kill()
            await self._proc.wait()
            self._proc = None
        self._end_queue()

    def _end_queue(self) -> None:
        """Schedule the end marker, dropping queued frames if that is the only way to make room."""
        if self._ended:
            return
        self._ended = True
        while self._queue.full():
            try:
                self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        self._queue.put_nowait(None)

    async def _publish(self, frame: VideoFrame) -> None:
        now = time.monotonic()
        seen = now - frame.ts_us / 1e6
        self.clock_offset = seen if self.clock_offset is None else min(self.clock_offset, seen)
        self.frames_total += 1
        self.bytes_total += len(frame.data)
        self.keyframes += frame.keyframe
        await self._queue.put(frame)

    async def _pump(self) -> None:
        demux = FlvDemuxer()
        h264 = H264Stream(self.settings.width, self.settings.height)
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *self.settings.command(self._ffmpeg),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                creationflags=subprocess_flags(),
            )
            self._stderr_task = asyncio.create_task(self._read_stderr())
            while chunk := await self._proc.stdout.read(256 * 1024):
                for tag in demux.feed(chunk):
                    for item in h264.push(tag):
                        if isinstance(item, VideoFormat):
                            self.format = item
                            if not self._ready.done():
                                self._ready.set_result(item)
                        else:
                            await self._publish(item)
            raise EncoderError("FFmpeg exited: " + " ".join(self._stderr)[-400:])
        except asyncio.CancelledError:
            pass
        except (StreamFormatError, OSError, ValueError, EncoderError) as exc:
            if not self._ready.done():
                self._ready.set_exception(exc)
        finally:
            self._end_queue()

    async def _read_stderr(self) -> None:
        try:
            while line := await self._proc.stderr.readline():
                self._stderr.append(line.decode("utf-8", "replace").strip())
        except (asyncio.CancelledError, OSError, ValueError):
            pass


def subprocess_flags() -> int:
    return subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
