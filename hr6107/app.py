from __future__ import annotations

import asyncio
import hmac
from contextlib import asynccontextmanager, suppress

from fastapi import Cookie, Depends, FastAPI, Header, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

from .config import Settings, load_settings
from .controller import TerminalController
from .events import EventBus
from .media import MediaHub
from .protocol import ProtocolProfile
from .storage import Storage
from .webrtc import WebRTCManager


class LoginRequest(BaseModel):
    token: str


class OfferRequest(BaseModel):
    sdp: str
    type: str = "offer"


def create_app(custom_settings: Settings | None = None, custom_profile: ProtocolProfile | None = None) -> FastAPI:
    app_settings: Settings = custom_settings or load_settings()
    api_token = app_settings.api_token() if app_settings.auth_required else ""
    storage = Storage(
        db_path=app_settings.db_path,
        snapshots_dir=app_settings.snapshots_dir,
        max_snapshots=app_settings.max_snapshots,
        max_event_logs=app_settings.max_event_logs,
    )
    events = EventBus(app_settings.log_path, storage=storage, tz_name=app_settings.timezone_name)
    profile = custom_profile or ProtocolProfile.load(app_settings.profile_path)
    media = MediaHub()
    controller = TerminalController(app_settings, profile, events, media, storage=storage)
    webrtc = WebRTCManager(media, events, controller.microphone_frame)

    def valid_token(value: str | None) -> bool:
        return bool(value) and hmac.compare_digest(value, api_token)

    async def require_auth(
        authorization: str | None = Header(default=None),
        x_api_token: str | None = Header(default=None),
        hr6107_session: str | None = Cookie(default=None),
    ) -> str:
        if not app_settings.auth_required:
            return "local-no-auth"
        bearer = None
        if authorization and authorization.lower().startswith("bearer "):
            bearer = authorization[7:].strip()
        supplied = bearer or x_api_token or hr6107_session
        if not valid_token(supplied):
            raise HTTPException(status_code=401, detail="需要有效的HR-6107访问令牌")
        return supplied

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await controller.start()
        try:
            yield
        finally:
            await webrtc.close()
            await controller.stop()

    fastapi_app = FastAPI(title="HR-6107 501 Software Terminal", version="0.2.0", lifespan=lifespan)
    fastapi_app.state.settings = app_settings
    fastapi_app.state.storage = storage
    fastapi_app.state.events = events
    fastapi_app.state.profile = profile
    fastapi_app.state.media = media
    fastapi_app.state.controller = controller
    fastapi_app.state.webrtc = webrtc

    @fastapi_app.get("/")
    async def index():
        return FileResponse(app_settings.base_dir / "haier_dashboard_v2.html", media_type="text/html")

    @fastapi_app.get("/health")
    async def health():
        return {"ok": True, "listener": controller.started}

    @fastapi_app.get("/api/state")
    async def get_state():
        return controller.snapshot()

    @fastapi_app.get("/api/storage/stats")
    async def get_storage_stats():
        return storage.summary()

    @fastapi_app.get("/api/calls")
    async def get_calls(
        limit: int = Query(default=30, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ):
        return {"calls": storage.list_calls(limit=limit, offset=offset)}

    @fastapi_app.get("/api/calls/{call_id}")
    async def get_call_detail(call_id: int):
        call = storage.get_call(call_id)
        if call is None:
            raise HTTPException(status_code=404, detail="呼叫记录不存在")
        return call

    @fastapi_app.get("/api/snapshots")
    async def get_snapshots(
        limit: int = Query(default=30, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
        call_id: int | None = Query(default=None),
    ):
        return {"snapshots": storage.list_snapshots(limit=limit, offset=offset, call_id=call_id)}

    @fastapi_app.get("/api/snapshots/{snapshot_id}/image")
    async def get_snapshot_image(snapshot_id: int):
        path = storage.snapshot_file_path(snapshot_id)
        if path is None:
            raise HTTPException(status_code=404, detail="抓拍照片不存在")
        return FileResponse(path, media_type="image/jpeg")

    @fastapi_app.post("/api/snapshots/capture")
    async def capture_snapshot(_: str = Depends(require_auth)):
        try:
            snap = await controller.capture_manual_snapshot()
            return {"ok": True, "snapshot": snap}
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @fastapi_app.delete("/api/snapshots/{snapshot_id}")
    async def delete_snapshot(snapshot_id: int, _: str = Depends(require_auth)):
        deleted = storage.delete_snapshot(snapshot_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="抓拍照片不存在")
        await events.publish("SYS", "info", f"已删除抓拍照片 #{snapshot_id}", snapshot_id=snapshot_id)
        return {"ok": True, "deleted": snapshot_id}

    @fastapi_app.get("/api/logs")
    async def get_logs(after: int = 0):
        return {"events": await events.since(after)}

    @fastapi_app.get("/api/logs/history")
    async def get_logs_history(
        limit: int = Query(default=100, ge=1, le=1000),
        offset: int = Query(default=0, ge=0),
        direction: str | None = Query(default=None),
        level: str | None = Query(default=None),
        call_id: int | None = Query(default=None),
    ):
        return {
            "events": storage.query_events(
                limit=limit,
                offset=offset,
                direction=direction,
                level=level,
                call_id=call_id,
            )
        }

    @fastapi_app.get("/api/profile")
    async def get_profile():
        return profile.public_summary()

    @fastapi_app.get("/api/auth")
    async def auth_status(_: str = Depends(require_auth)):
        return {"ok": True}

    @fastapi_app.post("/api/login")
    async def login(body: LoginRequest, response: Response):
        if not app_settings.auth_required:
            return {"ok": True, "auth_required": False}
        if not valid_token(body.token):
            raise HTTPException(status_code=401, detail="令牌错误")
        response.set_cookie(
            "hr6107_session",
            body.token,
            httponly=True,
            samesite="strict",
            secure=False,
            max_age=86400,
        )
        await events.publish("AUTH", "ok", "网页会话认证成功")
        return {"ok": True}

    @fastapi_app.post("/api/call/answer")
    async def answer(_: str = Depends(require_auth)):
        try:
            return {"ok": True, "result": await controller.answer()}
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @fastapi_app.post("/api/call/hangup")
    async def hangup(_: str = Depends(require_auth)):
        try:
            return {"ok": True, "result": await controller.hangup()}
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @fastapi_app.post("/api/call/reject")
    async def reject(_: str = Depends(require_auth)):
        try:
            return {"ok": True, "result": await controller.reject()}
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @fastapi_app.post("/api/unlock")
    async def unlock(request: Request, _: str = Depends(require_auth)):
        source = request.client.host if request.client else "unknown"
        try:
            return {"ok": True, "result": await controller.unlock(source)}
        except RuntimeError as exc:
            await events.publish("TX", "blocked", "开门请求未发送", source=source, error=str(exc))
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @fastapi_app.get("/api/stream/mjpeg")
    async def stream_mjpeg(
        request: Request,
        fps: float = Query(default=10.0, ge=1.0, le=20.0),
        token: str | None = Query(default=None),
    ):
        if app_settings.auth_required:
            auth_header = request.headers.get("authorization")
            bearer = auth_header[7:].strip() if auth_header and auth_header.lower().startswith("bearer ") else None
            supplied = bearer or request.headers.get("x-api-token") or request.cookies.get("hr6107_session") or token
            if not valid_token(supplied):
                raise HTTPException(status_code=401, detail="需要有效的HR-6107访问令牌")
        return StreamingResponse(
            media.iter_mjpeg_chunks(fps=fps),
            media_type="multipart/x-mixed-replace; boundary=frame",
            headers={
                "Cache-Control": "no-store, no-cache, must-revalidate",
                "Pragma": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    @fastapi_app.websocket("/ws/audio")
    async def websocket_audio(websocket: WebSocket):
        token = websocket.query_params.get("token") or websocket.cookies.get("hr6107_session")
        if app_settings.auth_required and not valid_token(token):
            await websocket.close(code=4401)
            return
        await websocket.accept()
        audio_queue = media.subscribe_audio()

        async def _tx_loop():
            while True:
                pcm = await audio_queue.get()
                await websocket.send_bytes(pcm)

        async def _rx_loop():
            while True:
                msg = await websocket.receive()
                if msg.get("type") == "websocket.disconnect":
                    return
                raw = msg.get("bytes")
                if raw:
                    await controller.microphone_pcm_8k(raw)

        tx_task = asyncio.create_task(_tx_loop())
        rx_task = asyncio.create_task(_rx_loop())
        try:
            done, pending = await asyncio.wait(
                {tx_task, rx_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            for task in done:
                with suppress(WebSocketDisconnect, asyncio.CancelledError, RuntimeError):
                    task.result()
        except WebSocketDisconnect:
            pass
        finally:
            for task in (tx_task, rx_task):
                if not task.done():
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task
            media.unsubscribe_audio(audio_queue)

    @fastapi_app.post("/api/webrtc/offer")
    async def offer(body: OfferRequest, _: str = Depends(require_auth)):
        return await webrtc.offer(body.sdp, body.type)

    @fastapi_app.websocket("/ws/events")
    async def websocket_events(websocket: WebSocket):
        token = websocket.query_params.get("token") or websocket.cookies.get("hr6107_session")
        if app_settings.auth_required and not valid_token(token):
            await websocket.close(code=4401)
            return
        await websocket.accept()
        queue = events.subscribe()
        try:
            await websocket.send_json({"type": "state", "data": controller.snapshot()})
            while True:
                event = await queue.get()
                await websocket.send_json({"type": "event", "data": event})
        except WebSocketDisconnect:
            pass
        finally:
            events.unsubscribe(queue)

    return fastapi_app


app = create_app()
settings: Settings = app.state.settings
storage: Storage = app.state.storage
events: EventBus = app.state.events
profile: ProtocolProfile = app.state.profile
media: MediaHub = app.state.media
controller: TerminalController = app.state.controller
webrtc: WebRTCManager = app.state.webrtc


def run() -> None:
    import uvicorn

    uvicorn.run(app, host=settings.web_host, port=settings.web_port, log_level="info")
