"""Incremental parsing of the H.264 FLV stream that FFmpeg writes to our pipe."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterator

_START_CODE = re.compile(b"\x00\x00\x01")
VIDEO_TAG = 9
_AVC = 7
_SEQ_HEADER, _NALU = 0, 1


class StreamFormatError(ValueError):
    """The bytes on the pipe are not laid out the way FFmpeg's FLV muxer writes them."""


@dataclass(slots=True)
class VideoFormat:
    """What a decoder needs to know before its first frame."""

    codec: str  # WebCodecs codec string such as "avc1.640028"
    description: bytes  # AVCDecoderConfigurationRecord
    width: int
    height: int


@dataclass(slots=True)
class VideoFrame:
    keyframe: bool
    ts_us: int  # capture time in microseconds, on a clock that starts near encoder start
    data: bytes  # access unit; each NAL unit is prefixed by its 4-byte big-endian length


@dataclass(slots=True)
class Tag:
    kind: int
    timestamp_ms: int
    data: bytes


def split_annexb(data: bytes) -> list[bytes]:
    """Split an Annex-B byte stream into NAL units, start codes removed."""
    starts = [m.start() for m in _START_CODE.finditer(data)]
    units = []
    for i, start in enumerate(starts):
        end = starts[i + 1] if i + 1 < len(starts) else len(data)
        if i + 1 < len(starts) and data[end - 1] == 0:  # next NAL uses a 4-byte start code
            end -= 1
        unit = data[start + 3 : end]
        if unit:
            units.append(unit)
    return units


def split_avcc(data: bytes) -> list[bytes]:
    """Split an access unit whose NAL units carry a 4-byte length prefix."""
    units = []
    pos = 0
    while pos + 4 <= len(data):
        size = int.from_bytes(data[pos : pos + 4], "big")
        unit = data[pos + 4 : pos + 4 + size]
        if size == 0 or len(unit) != size:
            return []
        units.append(unit)
        pos += 4 + size
    return units


def to_avcc(units: list[bytes]) -> bytes:
    """Join NAL units with 4-byte length prefixes, the layout WebCodecs and MP4 expect."""
    return b"".join(len(unit).to_bytes(4, "big") + unit for unit in units)


def build_avc_config(sps: bytes, pps: bytes) -> bytes:
    """Build an AVCDecoderConfigurationRecord from one SPS and one PPS."""
    return (
        bytes([1, sps[1], sps[2], sps[3], 0xFF, 0xE1])
        + len(sps).to_bytes(2, "big")
        + sps
        + bytes([1])
        + len(pps).to_bytes(2, "big")
        + pps
    )


def codec_string(avc_config: bytes) -> str:
    return "avc1.%02x%02x%02x" % (avc_config[1], avc_config[2], avc_config[3])


class FlvDemuxer:
    """Splits an FLV byte stream into tags as the bytes arrive."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self._header_pending = True

    def feed(self, chunk: bytes) -> Iterator[Tag]:
        self._buf += chunk
        buf = self._buf
        if self._header_pending:
            if len(buf) < 13:
                return
            if buf[0:3] != b"FLV":
                raise StreamFormatError("not an FLV stream")
            header_size = int.from_bytes(buf[5:9], "big")
            if len(buf) < header_size + 4:
                return
            del buf[: header_size + 4]  # file header plus the leading PreviousTagSize0
            self._header_pending = False
        while True:
            if len(buf) < 11:
                return
            data_size = int.from_bytes(buf[1:4], "big")
            total = 15 + data_size
            if len(buf) < total:
                return
            if int.from_bytes(buf[11 + data_size : total], "big") != 11 + data_size:
                raise StreamFormatError("PreviousTagSize mismatch")
            tag = Tag(buf[0], int.from_bytes(buf[4:7], "big") | buf[7] << 24, bytes(buf[11 : 11 + data_size]))
            del buf[:total]
            yield tag


class H264Stream:
    """Turns FLV tags into a decoder format and length-prefixed access units."""

    def __init__(self, width: int = 0, height: int = 0) -> None:
        self.width = width
        self.height = height
        self._sps: bytes | None = None
        self._pps: bytes | None = None
        self._config: bytes | None = None  # from the sequence header tag, if FFmpeg sends one
        self._announced = False

    def push(self, tag: Tag) -> Iterator[VideoFormat | VideoFrame]:
        if tag.kind != VIDEO_TAG or len(tag.data) < 5 or tag.data[0] & 0x0F != _AVC:
            return
        packet_type = tag.data[1]
        body = tag.data[5:]
        if packet_type == _SEQ_HEADER:
            self._config = body
            return
        if packet_type != _NALU:
            return
        annexb = body[:4] == b"\x00\x00\x00\x01" or body[:3] == b"\x00\x00\x01"
        units = split_annexb(body) if annexb else split_avcc(body)
        for unit in units:
            if unit[0] & 0x1F == 7:
                self._sps = unit
            elif unit[0] & 0x1F == 8:
                self._pps = unit
        if self._sps is not None and self._pps is not None:
            # the sets that travel with the frames are the ones the bitstream really uses
            self._config = build_avc_config(self._sps, self._pps)
        if self._config is None:
            return  # hold until an IDR brings the parameter sets
        if not self._announced:
            self._announced = True
            yield VideoFormat(codec_string(self._config), self._config, self.width, self.height)
        yield VideoFrame(tag.data[0] >> 4 == 1, tag.timestamp_ms * 1000, to_avcc(units) if annexb else body)
