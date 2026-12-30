from __future__ import annotations

import asyncio
import audioop
import time
from contextlib import suppress
from typing import TYPE_CHECKING

import av

from .config import Settings, local_now_iso
from .events import EventBus
from .media import MediaHub
from .protocol import ControlFrame, ProtocolProfile
from .state import CallState, TerminalState

if TYPE_CHECKING:
    from .storage import Storage

_TRIGGER_LABELS = {
    "ring": "来电",
    "answer": "接听",
    "manual": "手动",
}


class MediaProtocol(asyncio.DatagramProtocol):
    def __init__(self, controller: "TerminalController", kind: str):
        self.controller = controller
        self.kind = kind

    def datagram_received(self, data: bytes, addr):
        if addr[0] != self.controller.settings.door_ip:
            return
        asyncio.create_task(self.controller.handle_media(self.kind, data, addr))

    def error_received(self, exc):
        asyncio.create_task(self.controller.events.publish("SYS", "error", f"{self.kind} UDP错误", error=str(exc)))


class TerminalController:
    def __init__(
        self,
        settings: Settings,
        profile: ProtocolProfile,
        events: EventBus,
        media: MediaHub,
        storage: Storage | None = None,
    ):
        self.settings = settings
        self.profile = profile
        self.events = events
        self.media = media
        self.storage = storage
        self.state = TerminalState(timezone_name=settings.timezone_name)
        self.control_server: asyncio.Server | None = None
        self.transports: list[asyncio.DatagramTransport] = []
        self.media_transports: dict[str, asyncio.DatagramTransport] = {}
        self.audio_tx_transport: asyncio.DatagramTransport | None = None
        self.ring_timer: asyncio.Task | None = None
        self.last_unlock_at = 0.0
        self.started = False
        self.active_call_id: int | None = None
        self._call_answered = False
        self._call_started_mono = 0.0
        self._call_video_base = 0
        self._call_audio_base = 0
        self._call_audio_tx_base = 0
        self._snapshot_tasks: set[asyncio.Task] = set()
        self._audio_resampler = av.AudioResampler(format="s16", layout="mono", rate=8000)
        self._audio_tx_buffer = bytearray()
        self._audio_tx_sequence = 11
        self._audio_tx_packets = 0
        self._last_audio_tx_log_at = 0.0
        self._last_video_log_at = 0.0

        if self.storage is not None:
            stats = self.storage.summary()
            self.state.call_count = int(stats.get("total_calls", 0))
            self.state.last_call = stats.get("last_call")

    def _now_iso(self) -> str:
        return local_now_iso(self.settings.timezone_name, timespec="seconds")

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        self.control_server = await asyncio.start_server(
            self.handle_control,
            host=self.settings.listen_ip,
            port=self.settings.control_port,
        )
        for port, kind in ((self.settings.audio_port, "audio"), (self.settings.video_port, "video")):
            transport, _ = await loop.create_datagram_endpoint(
                lambda kind=kind: MediaProtocol(self, kind),
                local_addr=(self.settings.listen_ip, port),
            )
            self.transports.append(transport)
            self.media_transports[kind] = transport
        self.audio_tx_transport, _ = await loop.create_datagram_endpoint(
            asyncio.DatagramProtocol,
            local_addr=(self.settings.listen_ip, 0),
        )
        self.transports.append(self.audio_tx_transport)
        self.started = True
        await self.events.publish(
            "SYS",
            "ok",
            "501软件终端监听已启动",
            control=f"{self.settings.listen_ip}:{self.settings.control_port}",
            identity=self.settings.device_ip,
            audio=self.settings.audio_port,
            video=self.settings.video_port,
        )

    async def stop(self) -> None:
        if self.ring_timer:
            self.ring_timer.cancel()
            with suppress(asyncio.CancelledError):
                await self.ring_timer
            self.ring_timer = None
        for task in list(self._snapshot_tasks):
            task.cancel()
        if self._snapshot_tasks:
            await asyncio.gather(*list(self._snapshot_tasks), return_exceptions=True)
        self._finalize_active_call("ENDED", "service_stop")
        if self.control_server:
            self.control_server.close()
            await self.control_server.wait_closed()
        for transport in self.transports:
            transport.close()
        self.started = False
        await self.events.publish("SYS", "info", "501软件终端监听已停止")
        if self.storage is not None:
            self.storage.close()

    def _finalize_active_call(self, status: str, end_reason: str) -> None:
        call_id = self.active_call_id
        if call_id is None:
            return
        if self.storage is not None:
            self.storage.finish_call(
                call_id=call_id,
                ended_at=self._now_iso(),
                status=status,
                end_reason=end_reason,
                video_packets=max(0, self.state.video_packets - self._call_video_base),
                audio_packets=max(0, self.state.audio_packets - self._call_audio_base),
                audio_tx_packets=max(0, self._audio_tx_packets - self._call_audio_tx_base),
            )
        self.active_call_id = None
        self._call_answered = False

    def _schedule_snapshot(
        self,
        call_id: int | None,
        trigger: str,
        delay_seconds: float,
        require_new_after_seq: int | None = None,
    ) -> None:
        if self.storage is None:
            return
        task = asyncio.create_task(
            self._capture_auto_snapshot(
                call_id=call_id,
                trigger=trigger,
                delay_seconds=delay_seconds,
                min_monotonic=self._call_started_mono - 2.0,
                require_new_after_seq=require_new_after_seq,
            )
        )
        self._snapshot_tasks.add(task)
        task.add_done_callback(self._snapshot_tasks.discard)

    async def _capture_auto_snapshot(
        self,
        call_id: int | None,
        trigger: str,
        delay_seconds: float,
        min_monotonic: float,
        require_new_after_seq: int | None = None,
    ) -> None:
        if self.storage is None:
            return
        label = _TRIGGER_LABELS.get(trigger, trigger)
        try:
            if delay_seconds > 0:
                await asyncio.sleep(delay_seconds)
            frame = None
            timeout = self.settings.snapshot_wait_timeout_seconds
            if require_new_after_seq is not None:
                prefer_timeout = min(timeout, 5.0)
                frame, _ = await self.media.wait_for_frame(
                    min_seq=require_new_after_seq,
                    min_monotonic=min_monotonic,
                    timeout=prefer_timeout,
                )
                if frame is None:
                    frame, _ = self.media.get_latest_frame(min_monotonic=min_monotonic)
                if frame is None and timeout > prefer_timeout:
                    frame, _ = await self.media.wait_for_frame(
                        min_seq=0,
                        min_monotonic=min_monotonic,
                        timeout=timeout - prefer_timeout,
                    )
            else:
                frame, _ = await self.media.wait_for_frame(
                    min_seq=0,
                    min_monotonic=min_monotonic,
                    timeout=timeout,
                )

            if frame is None:
                await self.events.publish(
                    "SYS",
                    "warn",
                    f"{label}抓拍跳过：未收到可解码视频帧",
                    call_id=call_id,
                    trigger=trigger,
                )
                return

            encoded = await asyncio.to_thread(self.media.capture_jpeg, frame)
            if encoded is None:
                await self.events.publish(
                    "SYS",
                    "warn",
                    f"{label}抓拍跳过：视频帧为空",
                    call_id=call_id,
                    trigger=trigger,
                )
                return

            jpeg_bytes, width, height = encoded
            video_packets = max(0, self.state.video_packets - self._call_video_base)
            snap = self.storage.save_snapshot(
                jpeg_bytes=jpeg_bytes,
                captured_at=self._now_iso(),
                trigger=trigger,
                width=width,
                height=height,
                call_id=call_id,
                video_packets=video_packets,
            )
            await self.events.publish(
                "SYS",
                "ok",
                f"已保存{label}抓拍照片",
                call_id=call_id,
                snapshot_id=snap["id"],
                trigger=trigger,
                filename=snap["filename"],
                width=width,
                height=height,
                size_bytes=snap["size_bytes"],
                url=snap["url"],
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self.events.publish(
                "SYS",
                "error",
                f"{label}抓拍失败",
                call_id=call_id,
                trigger=trigger,
                error=str(exc),
            )

    async def capture_manual_snapshot(self) -> dict:
        if self.storage is None:
            raise RuntimeError("数据库存储未启用")
        frame, _ = self.media.get_latest_frame()
        if frame is None:
            raise RuntimeError("当前暂无可抓拍的视频画面")
        encoded = await asyncio.to_thread(self.media.capture_jpeg, frame)
        if encoded is None:
            raise RuntimeError("当前暂无可抓拍的视频画面")
        jpeg_bytes, width, height = encoded
        video_packets = (
            max(0, self.state.video_packets - self._call_video_base)
            if self.active_call_id is not None
            else self.state.video_packets
        )
        snap = self.storage.save_snapshot(
            jpeg_bytes=jpeg_bytes,
            captured_at=self._now_iso(),
            trigger="manual",
            width=width,
            height=height,
            call_id=self.active_call_id,
            video_packets=video_packets,
        )
        await self.events.publish(
            "SYS",
            "ok",
            "已保存手动抓拍照片",
            call_id=self.active_call_id,
            snapshot_id=snap["id"],
            trigger="manual",
            filename=snap["filename"],
            width=width,
            height=height,
            size_bytes=snap["size_bytes"],
            url=snap["url"],
        )
        return snap

    async def handle_control(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername")
        remote_ip = peer[0] if peer else "unknown"
        if remote_ip != self.settings.door_ip:
            await self.events.publish("RX", "warn", "拒绝非门口机控制连接", remote=remote_ip)
            writer.close()
            await writer.wait_closed()
            return
        try:
            header = await asyncio.wait_for(reader.readexactly(4), timeout=5)
            declared = int.from_bytes(header[2:4], "big")
            if header[:2] != b"\xff\xff" or declared > 4092:
                raise ValueError("invalid HR-6107 control header")
            payload = header + await asyncio.wait_for(reader.readexactly(declared), timeout=5)
            self.state.rx_bytes += len(payload)
            frame = ControlFrame.parse(payload)
            await self.events.publish(
                "RX",
                "call" if frame.kind == "call_start" else "info",
                f"控制报文 {frame.kind}",
                call_id=self.active_call_id,
                remote=remote_ip,
                bytes=len(payload),
                hex=payload.hex(),
            )
            if frame.kind == "call_start":
                await self.on_ring()
            elif frame.kind == "call_end":
                await self.on_remote_end()
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, ValueError) as exc:
            self.state.last_error = str(exc)
            await self.events.publish(
                "RX",
                "error",
                "控制报文解析失败",
                call_id=self.active_call_id,
                error=str(exc),
            )
        finally:
            writer.close()
            with suppress(Exception):
                await writer.wait_closed()

    async def on_ring(self) -> None:
        if self.state.call_state not in {CallState.IDLE, CallState.ERROR}:
            await self.events.publish(
                "SYS",
                "warn",
                "重复来电通知",
                call_id=self.active_call_id,
                state=self.state.call_state,
            )
            return
        self.state.ring()
        self._call_answered = False
        self._call_started_mono = time.monotonic()
        self._call_video_base = self.state.video_packets
        self._call_audio_base = self.state.audio_packets
        self._call_audio_tx_base = self._audio_tx_packets
        if self.storage is not None:
            self.active_call_id = self.storage.create_call(
                started_at=self.state.last_call or self._now_iso(),
                door_ip=self.settings.door_ip,
            )
        else:
            self.active_call_id = None
        await self.events.publish(
            "STATE",
            "call",
            "501来电",
            call_id=self.active_call_id,
            state=self.state.call_state,
        )
        self._schedule_snapshot(
            call_id=self.active_call_id,
            trigger="ring",
            delay_seconds=self.settings.snapshot_ring_delay_seconds,
        )
        if self.profile.command_available("call_ack"):
            try:
                await self.send_command("call_ack")
                await self.events.publish("TX", "ok", "501来电确认已发送", call_id=self.active_call_id)
            except Exception as exc:
                self.state.last_error = str(exc)
                await self.events.publish(
                    "TX",
                    "error",
                    "501来电确认失败",
                    call_id=self.active_call_id,
                    error=str(exc),
                )
        if self.ring_timer:
            self.ring_timer.cancel()
        self.ring_timer = asyncio.create_task(self._ring_timeout())

    async def _ring_timeout(self) -> None:
        await asyncio.sleep(self.settings.ring_timeout_seconds)
        if self.state.call_state == CallState.RINGING:
            call_id = self.active_call_id
            self.state.transition(CallState.IDLE)
            self._finalize_active_call("MISSED", "timeout")
            await self.events.publish("STATE", "info", "来电超时", call_id=call_id, state=self.state.call_state)

    async def on_remote_end(self) -> None:
        if self.ring_timer:
            self.ring_timer.cancel()
            self.ring_timer = None
        call_id = self.active_call_id
        end_status = "ENDED" if self._call_answered else "MISSED"
        if self.state.call_state != CallState.IDLE:
            if self.state.call_state not in {CallState.ENDING, CallState.ERROR}:
                self.state.transition(CallState.ENDING)
            self.state.transition(CallState.IDLE)
        self._finalize_active_call(end_status, "remote_end")
        await self.events.publish("STATE", "info", "门口机结束会话", call_id=call_id, state=self.state.call_state)

    async def handle_media(self, kind: str, data: bytes, addr) -> None:
        try:
            if kind == "video":
                self.state.video_packets += 1
                decoded = await self.media.feed_video(data)
                now = time.monotonic()
                if decoded and now - self._last_video_log_at >= 1.0:
                    self._last_video_log_at = now
                    await self.events.publish(
                        "RX",
                        "media",
                        "解码视频帧",
                        call_id=self.active_call_id,
                        packets=self.state.video_packets,
                        frames=decoded,
                    )
            else:
                self.state.audio_packets += 1
                await self.media.feed_audio(data)
        except Exception as exc:
            self.state.last_error = str(exc)
            await self.events.publish(
                "RX",
                "error",
                f"{kind}媒体解析失败",
                call_id=self.active_call_id,
                error=str(exc),
                bytes=len(data),
            )

    async def answer(self) -> dict:
        if self.state.call_state != CallState.RINGING:
            raise RuntimeError("当前没有可接听的来电")
        if self.ring_timer:
            self.ring_timer.cancel()
            self.ring_timer = None
        self.state.transition(CallState.CONNECTING)
        self._audio_tx_buffer.clear()
        self._audio_tx_packets = 0
        self._call_audio_tx_base = 0
        self._audio_tx_sequence = (
            self.profile.audio_tx_config().get("initial_sequence", 11)
            if self.profile.audio_tx_verified
            else 11
        )
        frame_seq_before_answer = self.media.frame_seq
        result = await self.send_command("answer")
        self.state.transition(CallState.ACTIVE)
        self._call_answered = True
        if self.storage is not None and self.active_call_id is not None:
            self.storage.mark_call_answered(self.active_call_id, self._now_iso())
        await self.events.publish(
            "STATE",
            "ok",
            "通话已接听",
            call_id=self.active_call_id,
            state=self.state.call_state,
        )
        self._schedule_snapshot(
            call_id=self.active_call_id,
            trigger="answer",
            delay_seconds=self.settings.snapshot_answer_delay_seconds,
            require_new_after_seq=frame_seq_before_answer,
        )
        return result

    async def hangup(self) -> dict:
        if self.state.call_state not in {CallState.RINGING, CallState.CONNECTING, CallState.ACTIVE}:
            raise RuntimeError("当前没有可挂断的会话")
        if self.ring_timer:
            self.ring_timer.cancel()
            self.ring_timer = None
        call_id = self.active_call_id
        self.state.transition(CallState.ENDING)
        result = await self.send_command("hangup")
        self.state.transition(CallState.IDLE)
        self._finalize_active_call("ENDED", "hangup")
        await self.events.publish("STATE", "ok", "会话已挂断", call_id=call_id, state=self.state.call_state)
        return result

    async def reject(self) -> dict:
        if self.state.call_state != CallState.RINGING:
            raise RuntimeError("当前没有可拒绝的来电")
        if self.ring_timer:
            self.ring_timer.cancel()
            self.ring_timer = None
        call_id = self.active_call_id
        self.state.transition(CallState.ENDING)
        result = await self.send_command("reject_or_cancel")
        self.state.transition(CallState.IDLE)
        self._finalize_active_call("REJECTED", "reject")
        await self.events.publish("STATE", "ok", "来电已拒绝", call_id=call_id, state=self.state.call_state)
        return result

    async def unlock(self, source: str) -> dict:
        if not self.profile.command_available("unlock"):
            raise RuntimeError("开门命令未验证，不允许发送")
        now = time.monotonic()
        remaining = self.settings.unlock_cooldown_seconds - (now - self.last_unlock_at)
        if remaining > 0:
            raise RuntimeError(f"开门限频中，请等待 {remaining:.1f} 秒")
        if not self.settings.unlock_idle_enabled and self.state.call_state != CallState.ACTIVE:
            raise RuntimeError("开门仅在通话中可用，当前无通话")
        result = await self.send_command("unlock")
        self.last_unlock_at = now
        if self.storage is not None and self.active_call_id is not None:
            self.storage.mark_call_unlocked(self.active_call_id, self._now_iso(), source)
        await self.events.publish(
            "TX",
            "audit",
            "开门命令已发送",
            call_id=self.active_call_id,
            source=source,
            result=result,
        )
        return result

    async def send_command(self, name: str) -> dict:
        payload = self.profile.command(name)
        await self.events.publish(
            "TX",
            "info",
            f"发送控制命令 {name}",
            call_id=self.active_call_id,
            bytes=len(payload),
        )
        _reader, writer = await asyncio.wait_for(
            asyncio.open_connection(self.settings.door_ip, self.settings.control_port),
            timeout=3,
        )
        try:
            writer.write(payload)
            await writer.drain()
            self.state.tx_bytes += len(payload)
            await self.events.publish(
                "TX",
                "ok",
                f"命令 {name} 已完成TCP发送",
                call_id=self.active_call_id,
                bytes=len(payload),
            )
            return {"command": name, "sent": len(payload), "tcp_sent": True}
        finally:
            writer.close()
            with suppress(Exception):
                await writer.wait_closed()

    async def _send_pcm_8k(self, pcm_bytes: bytes) -> None:
        if not pcm_bytes or not self.profile.audio_tx_verified:
            return
        config = self.profile.audio_tx_config()
        if config["codec"].lower() != "pcmu" or config["sample_rate"] != 8000:
            raise RuntimeError("only verified PCMU/8000 audio TX profiles are supported")
        # Ensure 16-bit sample alignment.
        usable = len(pcm_bytes) - (len(pcm_bytes) % 2)
        if usable <= 0:
            return
        self._audio_tx_buffer.extend(pcm_bytes[:usable])
        chunk_size = config["packet_samples"] * 2
        transport = self.audio_tx_transport
        if transport is None:
            return
        while len(self._audio_tx_buffer) >= chunk_size:
            pcm = bytes(self._audio_tx_buffer[:chunk_size])
            del self._audio_tx_buffer[:chunk_size]
            header = bytearray(config["header"])
            offset = config["sequence_offset"]
            if offset is not None:
                size = config["sequence_size"]
                if offset < 0 or offset + size > len(header):
                    raise RuntimeError("audio TX sequence field lies outside the 20-byte header")
                modulo = 1 << (size * 8)
                header[offset : offset + size] = (self._audio_tx_sequence % modulo).to_bytes(
                    size, config["sequence_byteorder"]
                )
            timestamp_ns = time.time_ns()
            seconds, nanoseconds = divmod(timestamp_ns, 1_000_000_000)
            microseconds = nanoseconds // 1_000
            seconds_offset = config.get("time_seconds_offset")
            microseconds_offset = config.get("time_microseconds_offset")
            if seconds_offset is not None:
                header[seconds_offset : seconds_offset + 4] = seconds.to_bytes(4, "big")
            if microseconds_offset is not None:
                header[microseconds_offset : microseconds_offset + 4] = microseconds.to_bytes(4, "big")
            packet = bytes(header) + audioop.lin2ulaw(pcm, 2)
            transport.sendto(packet, (self.settings.door_ip, self.settings.audio_port))
            self._audio_tx_sequence += 1
            self._audio_tx_packets += 1
            self.state.tx_bytes += len(packet)
            now = time.monotonic()
            if now - self._last_audio_tx_log_at >= 1.0:
                self._last_audio_tx_log_at = now
                await self.events.publish(
                    "TX",
                    "media",
                    "麦克风音频已发送",
                    call_id=self.active_call_id,
                    packets=self._audio_tx_packets,
                    bytes=len(packet),
                    sequence=self._audio_tx_sequence - 1,
                )

    async def microphone_pcm_8k(self, pcm_bytes: bytes) -> None:
        await self._send_pcm_8k(pcm_bytes)

    async def microphone_frame(self, frame) -> None:
        if not self.profile.audio_tx_verified:
            return
        chunks = bytearray()
        for converted in self._audio_resampler.resample(frame):
            # PyAV planes can contain alignment padding. Only consume real PCM
            # samples, otherwise the packet cadence and audio become corrupted.
            pcm_size = converted.samples * 2
            chunks.extend(bytes(converted.planes[0])[:pcm_size])
        await self._send_pcm_8k(bytes(chunks))

    def snapshot(self) -> dict:
        result = self.state.snapshot()
        result.update(
            {
                "listener": "online" if self.started else "offline",
                "device_ip": self.settings.device_ip,
                "door_ip": self.settings.door_ip,
                "auth_required": self.settings.auth_required,
                "active_call_id": self.active_call_id,
                "ports": {
                    "control": self.settings.control_port,
                    "audio": self.settings.audio_port,
                    "video": self.settings.video_port,
                },
                "protocol": self.profile.public_summary(),
                "actions": {
                    "answer": self.profile.command_available("answer"),
                    "hangup": self.profile.command_available("hangup"),
                    "unlock": self.profile.command_available("unlock"),
                    "unlock_idle_enabled": self.settings.unlock_idle_enabled,
                    "talk": self.profile.audio_tx_verified,
                },
                "storage": self.storage.summary() if self.storage is not None else None,
            }
        )
        return result
