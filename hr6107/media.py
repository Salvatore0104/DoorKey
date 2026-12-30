from __future__ import annotations

import asyncio
import audioop
import time
from fractions import Fraction
from typing import Any, AsyncIterator

import av
from aiortc import AudioStreamTrack, VideoStreamTrack

from .protocol import AudioPacket, VideoPacket

_PLACEHOLDER_JPEG_CACHE: dict[tuple[int, int], bytes] = {}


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


def encode_placeholder_jpeg(width: int = 352, height: int = 240) -> bytes:
    key = (int(width), int(height))
    cached = _PLACEHOLDER_JPEG_CACHE.get(key)
    if cached is not None:
        return cached
    frame = av.VideoFrame(key[0], key[1], "yuv420p")
    for index, plane in enumerate(frame.planes):
        plane.update(bytes([20 if index == 0 else 128]) * plane.buffer_size)
    data = encode_frame_jpeg(frame)
    _PLACEHOLDER_JPEG_CACHE[key] = data
    return data


def _mjpeg_part(jpeg: bytes) -> bytes:
    header = (
        b"--frame\r\n"
        b"Content-Type: image/jpeg\r\n"
        + f"Content-Length: {len(jpeg)}\r\n\r\n".encode("ascii")
    )
    return header + jpeg + b"\r\n"


class MediaHub:
    def __init__(self) -> None:
        self.video_queue: asyncio.Queue = asyncio.Queue(maxsize=4)
        self.audio_queue: asyncio.Queue = asyncio.Queue(maxsize=30)
        self._audio_subscribers: set[asyncio.Queue[bytes]] = set()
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

    def subscribe_audio(self) -> asyncio.Queue[bytes]:
        queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=25)
        self._audio_subscribers.add(queue)
        return queue

    def unsubscribe_audio(self, queue: asyncio.Queue[bytes]) -> None:
        self._audio_subscribers.discard(queue)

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

    async def iter_mjpeg_chunks(self, fps: float = 10.0) -> AsyncIterator[bytes]:
        min_interval = 1.0 / max(1.0, float(fps))
        last_seq = -1
        last_emit_at = 0.0

        while True:
            frame, seq = self.get_latest_frame()
            if frame is None:
                jpeg = await asyncio.to_thread(
                    encode_placeholder_jpeg, self.video_width, self.video_height
                )
                yield _mjpeg_part(jpeg)
                last_emit_at = time.monotonic()
                await self.wait_for_frame(min_seq=seq, timeout=2.0)
                continue

            if seq == last_seq:
                new_frame, new_seq = await self.wait_for_frame(min_seq=last_seq, timeout=2.0)
                if new_frame is not None:
                    frame, seq = new_frame, new_seq
                else:
                    # Keepalive re-emit prevents proxies/browsers from timing out while idle.
                    frame, seq = self.get_latest_frame()
                    if frame is None:
                        continue

            elapsed = time.monotonic() - last_emit_at
            if elapsed < min_interval and last_emit_at > 0:
                await asyncio.sleep(min_interval - elapsed)
                frame, seq = self.get_latest_frame()
                if frame is None:
                    continue

            encoded = await asyncio.to_thread(self.capture_jpeg, frame)
            if encoded is None:
                continue
            jpeg, _w, _h = encoded
            last_seq = seq
            last_emit_at = time.monotonic()
            yield _mjpeg_part(jpeg)

    async def feed_audio(self, datagram: bytes) -> int:
        packet = AudioPacket.parse(datagram)
        pcm = audioop.ulaw2lin(packet.pcmu, 2)
        for subscriber in tuple(self._audio_subscribers):
            _replace_latest(subscriber, pcm)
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
