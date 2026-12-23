from __future__ import annotations

import asyncio
import audioop
import time
from fractions import Fraction
from typing import Any

import av
from aiortc import AudioStreamTrack, VideoStreamTrack

from .protocol import AudioPacket, VideoPacket


def _replace_latest(queue: asyncio.Queue, item: Any) -> None:
    if queue.full():
        try:
            queue.get_nowait()
        except asyncio.QueueEmpty:
            pass
    queue.put_nowait(item)


def encode_frame_jpeg(frame: av.VideoFrame) -> bytes:
    """Encode an av.VideoFrame into JPEG bytes using PyAV's MJPEG encoder."""
    # Reformat produces an independent yuvj420p frame copy so PTS/playback is unaffected.
    reformatted = frame.reformat(format="yuvj420p")
    reformatted.pts = 0
    reformatted.time_base = Fraction(1, 25)
    encoder = av.CodecContext.create("mjpeg", "w")
    encoder.width = reformatted.width
    encoder.height = reformatted.height
    encoder.pix_fmt = "yuvj420p"
    encoder.time_base = Fraction(1, 25)
    encoder.options = {"qmin": "2", "qmax": "5"}
    packets = list(encoder.encode(reformatted)) + list(encoder.encode(None))
    data = b"".join(bytes(packet) for packet in packets)
    if not data:
        raise RuntimeError("MJPEG encoder returned empty bytes")
    return data


class MediaHub:
    def __init__(self) -> None:
        self.video_queue: asyncio.Queue = asyncio.Queue(maxsize=4)
        self.audio_queue: asyncio.Queue = asyncio.Queue(maxsize=30)
        self.video_decoder = av.CodecContext.create("h264", "r")
        self.video_width = 352
        self.video_height = 240
        self._last_video_frame: Any = None
        self.frame_seq: int = 0
        self.last_frame_monotonic: float = 0.0
        self._frame_waiters: set[asyncio.Event] = set()

    def _notify_frame_waiters(self) -> None:
        for waiter in tuple(self._frame_waiters):
            waiter.set()

    async def feed_video(self, datagram: bytes) -> int:
        packet = VideoPacket.parse(datagram)
        decoded = 0
        for encoded in self.video_decoder.parse(packet.annex_b):
            for frame in self.video_decoder.decode(encoded):
                self.video_width = frame.width
                self.video_height = frame.height
                self._last_video_frame = frame
                self.frame_seq += 1
                self.last_frame_monotonic = time.monotonic()
                _replace_latest(self.video_queue, frame)
                self._notify_frame_waiters()
                decoded += 1
        return decoded

    def get_latest_frame(self, min_monotonic: float | None = None) -> tuple[av.VideoFrame | None, int]:
        frame = self._last_video_frame
        if frame is None:
            return None, self.frame_seq
        if min_monotonic is not None and self.last_frame_monotonic < min_monotonic:
            return None, self.frame_seq
        return frame, self.frame_seq

    async def wait_for_frame(
        self,
        min_seq: int = 0,
        min_monotonic: float | None = None,
        timeout: float = 10.0,
    ) -> tuple[av.VideoFrame | None, int]:
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            frame = self._last_video_frame
            if frame is not None and self.frame_seq > min_seq:
                if min_monotonic is None or self.last_frame_monotonic >= min_monotonic:
                    return frame, self.frame_seq
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None, self.frame_seq
            waiter = asyncio.Event()
            self._frame_waiters.add(waiter)
            try:
                await asyncio.wait_for(waiter.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                return None, self.frame_seq
            finally:
                self._frame_waiters.discard(waiter)

    def capture_jpeg(self, frame: av.VideoFrame | None = None) -> tuple[bytes, int, int] | None:
        target = frame if frame is not None else self._last_video_frame
        if target is None:
            return None
        jpeg = encode_frame_jpeg(target)
        return jpeg, int(target.width), int(target.height)

    async def feed_audio(self, datagram: bytes) -> int:
        packet = AudioPacket.parse(datagram)
        pcm = audioop.ulaw2lin(packet.pcmu, 2)
        frame = av.AudioFrame(format="s16", layout="mono", samples=len(pcm) // 2)
        frame.sample_rate = 8000
        frame.time_base = Fraction(1, 8000)
        frame.planes[0].update(pcm)
        _replace_latest(self.audio_queue, frame)
        return len(packet.pcmu)


class HaierVideoTrack(VideoStreamTrack):
    def __init__(self, hub: MediaHub):
        super().__init__()
        self.hub = hub

    async def recv(self):
        pts, time_base = await self.next_timestamp()
        try:
            frame = await asyncio.wait_for(self.hub.video_queue.get(), timeout=0.1)
        except asyncio.TimeoutError:
            if self.hub._last_video_frame is not None:
                frame = self.hub._last_video_frame
            else:
                frame = av.VideoFrame(self.hub.video_width, self.hub.video_height, "yuv420p")
                for index, plane in enumerate(frame.planes):
                    plane.update(bytes([16 if index == 0 else 128]) * plane.buffer_size)
        frame.pts = pts
        frame.time_base = time_base
        return frame


class HaierAudioTrack(AudioStreamTrack):
    def __init__(self, hub: MediaHub):
        super().__init__()
        self.hub = hub
        self._pts = 0

    async def recv(self):
        try:
            frame = await asyncio.wait_for(self.hub.audio_queue.get(), timeout=0.15)
        except asyncio.TimeoutError:
            frame = av.AudioFrame(format="s16", layout="mono", samples=512)
            frame.sample_rate = 8000
            frame.time_base = Fraction(1, 8000)
            frame.planes[0].update(bytes(1024))
        frame.pts = self._pts
        frame.time_base = Fraction(1, 8000)
        self._pts += frame.samples
        return frame
