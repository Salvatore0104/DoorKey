from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import av
from fastapi.testclient import TestClient

from hr6107.app import create_app
from hr6107.config import Settings
from hr6107.controller import TerminalController
from hr6107.events import EventBus
from hr6107.media import MediaHub, encode_frame_jpeg
from hr6107.protocol import ProtocolProfile
from hr6107.state import CallState
from hr6107.storage import Storage


def _make_video_frame(luma: int = 120, width: int = 352, height: int = 240) -> av.VideoFrame:
    frame = av.VideoFrame(width, height, "yuv420p")
    for idx, plane in enumerate(frame.planes):
        fill = luma if idx == 0 else 128
        plane.update(bytes([fill]) * plane.buffer_size)
    return frame


def _verified_profile() -> ProtocolProfile:
    return ProtocolProfile.load(Path("protocol_profile.json"))


def test_encode_frame_jpeg_produces_valid_jpeg():
    frame = _make_video_frame(140)
    jpeg = encode_frame_jpeg(frame)
    assert jpeg.startswith(b"\xff\xd8")
    assert jpeg.endswith(b"\xff\xd9")
    assert len(jpeg) > 500


def test_storage_lifecycle_pruning_and_safety(tmp_path: Path):
    storage = Storage(
        db_path=tmp_path / "hr6107.db",
        snapshots_dir=tmp_path / "snapshots",
        max_snapshots=2,
        max_event_logs=100,
    )
    try:
        call_id = storage.create_call("2026-12-23T10:00:00+08:00", "172.30.2.36")
        storage.mark_call_answered(call_id, "2026-12-23T10:00:05+08:00")
        storage.mark_call_unlocked(call_id, "2026-12-23T10:00:08+08:00", "10.10.1.100")

        jpeg = encode_frame_jpeg(_make_video_frame(100))
        s1 = storage.save_snapshot(jpeg, "2026-12-23T10:00:01+08:00", "ring", 352, 240, call_id=call_id, video_packets=10)
        s2 = storage.save_snapshot(jpeg, "2026-12-23T10:00:06+08:00", "answer", 352, 240, call_id=call_id, video_packets=20)
        s3 = storage.save_snapshot(jpeg, "2026-12-23T10:00:09+08:00", "manual", 352, 240, call_id=call_id, video_packets=30)

        # s1 should be pruned on disk and in DB because max_snapshots=2
        assert storage.get_snapshot(s1["id"]) is None
        assert not (tmp_path / "snapshots" / s1["filename"]).exists()
        assert storage.snapshot_file_path(s2["id"]) is not None
        assert storage.snapshot_file_path(s3["id"]) is not None

        # Path traversal attempt must fail safely
        with storage._lock:
            storage._conn.execute("UPDATE snapshots SET filename = '../evil.jpg' WHERE id = ?", (s2["id"],))
            storage._conn.commit()
        assert storage.snapshot_file_path(s2["id"]) is None

        storage.finish_call(call_id, "2026-12-23T10:00:15+08:00", "ENDED", "hangup", 50, 25, 10)
        detail = storage.get_call(call_id)
        assert detail is not None
        assert detail["unlocked"] is True
        assert detail["snapshot_count"] == 2
        assert detail["video_packets"] == 50

        assert storage.delete_snapshot(s3["id"]) is True
        assert storage.delete_snapshot(s3["id"]) is False
        assert storage.get_call(call_id)["snapshot_count"] == 1

        stats = storage.summary()
        assert stats["total_calls"] == 1
        assert stats["total_snapshots"] == 1
        assert stats["db_size_bytes"] > 0

        # Event pruning check
        for idx in range(120):
            storage.record_event(f"2026-12-23T10:01:{idx%60:02d}+08:00", "SYS", "info", f"msg-{idx}", {"i": idx}, call_id=call_id)
        removed = storage.prune_events()
        assert removed == 20
        assert storage.summary()["total_events"] == 100
    finally:
        storage.close()


def test_event_bus_persists_and_reloads_from_sqlite(tmp_path: Path):
    storage = Storage(tmp_path / "hr6107.db", tmp_path / "snapshots")
    try:
        bus1 = EventBus(tmp_path / "events.jsonl", storage=storage)
        e1 = asyncio.run(bus1.publish("SYS", "ok", "startup", call_id=None, port=46752))
        e2 = asyncio.run(bus1.publish("STATE", "call", "ring", call_id=1))
        assert e2["id"] > e1["id"]
        assert "+08:00" in e1["time"]

        # Simulate restart
        bus2 = EventBus(tmp_path / "events.jsonl", storage=storage)
        reloaded = asyncio.run(bus2.since(0))
        assert len(reloaded) == 2
        assert reloaded[0]["id"] == e1["id"]
        assert reloaded[1]["message"] == "ring"
        e3 = asyncio.run(bus2.publish("TX", "ok", "ack", call_id=1))
        assert e3["id"] > e2["id"]
    finally:
        storage.close()


def test_controller_auto_captures_on_ring_and_answer(tmp_path: Path):
    async def scenario():
        settings = Settings(
            base_dir=Path("."),
            data_dir=tmp_path,
            snapshot_ring_delay_seconds=0.05,
            snapshot_answer_delay_seconds=0.05,
            snapshot_wait_timeout_seconds=3.0,
            ring_timeout_seconds=10.0,
        )
        storage = Storage(settings.db_path, settings.snapshots_dir)
        events = EventBus(settings.log_path, storage=storage, tz_name=settings.timezone_name)
        media = MediaHub()
        controller = TerminalController(settings, _verified_profile(), events, media, storage=storage)
        controller.send_command = AsyncMock(return_value={"command": "mock", "sent": 30, "tcp_sent": True})

        def push_frame(luma: int):
            import time

            frame = _make_video_frame(luma)
            media._last_video_frame = frame
            media.frame_seq += 1
            media.last_frame_monotonic = time.monotonic()
            media._notify_frame_waiters()

        await controller.on_ring()
        push_frame(90)
        await asyncio.sleep(0.25)

        assert controller.active_call_id is not None
        call_id = controller.active_call_id

        await controller.answer()
        push_frame(180)
        await asyncio.sleep(0.25)

        await controller.unlock("10.10.1.99")
        await controller.hangup()

        assert controller.state.call_state == CallState.IDLE
        assert controller.active_call_id is None

        call = storage.get_call(call_id)
        assert call is not None
        assert call["status"] == "ENDED"
        assert call["end_reason"] == "hangup"
        assert call["answered_at"] is not None
        assert call["unlocked"] is True
        assert call["unlock_source"] == "10.10.1.99"
        triggers = [s["trigger"] for s in call["snapshots"]]
        assert "ring" in triggers
        assert "answer" in triggers
        for snap in call["snapshots"]:
            img_path = storage.snapshot_file_path(snap["id"])
            assert img_path is not None and img_path.stat().st_size > 500

        # Rejected call flow
        await controller.on_ring()
        reject_id = controller.active_call_id
        await controller.reject()
        rejected = storage.get_call(reject_id)
        assert rejected is not None and rejected["status"] == "REJECTED"

        await controller.stop()

    asyncio.run(scenario())


def test_api_endpoints_for_storage_and_snapshots(tmp_path: Path):
    settings = Settings(
        base_dir=Path("."),
        data_dir=tmp_path,
        control_port=0,
        audio_port=0,
        video_port=0,
        auth_required=False,
    )
    app = create_app(custom_settings=settings, custom_profile=_verified_profile())
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        page = client.get("/")
        assert page.status_code == 200
        assert "呼叫记录与抓拍相册" in page.text

        stats = client.get("/api/storage/stats").json()
        assert stats["total_calls"] == 0
        assert stats["total_snapshots"] == 0
        assert stats["total_events"] >= 1

        # Manual capture before any video frame returns 409
        assert client.post("/api/snapshots/capture").status_code == 409

        # Inject a decoded frame and capture manually
        import time

        app.state.media._last_video_frame = _make_video_frame(160)
        app.state.media.frame_seq += 1
        app.state.media.last_frame_monotonic = time.monotonic()

        cap = client.post("/api/snapshots/capture")
        assert cap.status_code == 200
        snap = cap.json()["snapshot"]
        assert snap["trigger"] == "manual"

        img = client.get(f"/api/snapshots/{snap['id']}/image")
        assert img.status_code == 200
        assert img.headers["content-type"] == "image/jpeg"
        assert img.content.startswith(b"\xff\xd8")

        snaps = client.get("/api/snapshots").json()["snapshots"]
        assert len(snaps) == 1

        history = client.get("/api/logs/history?direction=SYS").json()["events"]
        assert any("手动抓拍照片" in item["message"] for item in history)

        assert client.get("/api/calls/999").status_code == 404
        assert client.delete(f"/api/snapshots/{snap['id']}").status_code == 200
        assert client.get(f"/api/snapshots/{snap['id']}/image").status_code == 404


def test_mjpeg_stream_and_audio_ws(tmp_path: Path):
    settings = Settings(
        base_dir=Path("."),
        data_dir=tmp_path,
        control_port=0,
        audio_port=0,
        video_port=0,
        auth_required=False,
    )
    app = create_app(custom_settings=settings, custom_profile=_verified_profile())
    with TestClient(app) as client:
        # Verify MJPEG stream yields a multipart JPEG frame immediately
        with client.stream("GET", "/api/stream/mjpeg?fps=10") as resp:
            assert resp.status_code == 200
            assert "multipart/x-mixed-replace" in resp.headers["content-type"]
            buf = b""
            for chunk in resp.iter_bytes():
                buf += chunk
                if b"\xff\xd9" in buf:
                    break
            assert b"--frame" in buf
            assert b"Content-Type: image/jpeg" in buf
            assert b"\xff\xd8" in buf and b"\xff\xd9" in buf

        # Verify MediaHub audio subscriber receives decoded 16-bit PCM bytes
        media: MediaHub = app.state.media
        q = media.subscribe_audio()
        try:
            fake_audio_dgram = bytes(20) + b"\xff" * 512
            size = asyncio.run(media.feed_audio(fake_audio_dgram))
            assert size == 512
            pcm = q.get_nowait()
            assert len(pcm) == 1024
        finally:
            media.unsubscribe_audio(q)

        # Verify /ws/audio streams binary PCM frames
        with client.websocket_connect("/ws/audio") as ws:
            client.portal.call(media.feed_audio, bytes(20) + b"\x7f" * 512)
            data = ws.receive_bytes()
            assert len(data) == 1024
