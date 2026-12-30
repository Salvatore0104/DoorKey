from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import timedelta
from urllib.parse import urlencode, urlparse, urlunparse

from aiohttp import ClientError, ClientResponseError, ClientTimeout, WSMsgType, web

from homeassistant.components.http import HomeAssistantView
from homeassistant.components.http.auth import async_sign_path
from homeassistant.core import HomeAssistant

from .const import DOMAIN, MEDIA_SIGN_TTL_MINUTES


def register_views(hass: HomeAssistant) -> None:
    data = hass.data.setdefault(DOMAIN, {})
    if data.get("views_registered"):
        return
    hass.http.register_view(HR6107StateView())
    hass.http.register_view(HR6107CallsView())
    hass.http.register_view(HR6107SnapshotImageView())
    hass.http.register_view(HR6107MediaUrlsView())
    hass.http.register_view(HR6107MjpegStreamView())
    hass.http.register_view(HR6107AudioWsView())
    hass.http.register_view(HR6107QuickUnlockView())
    hass.http.register_view(HR6107ActionView("answer", "/api/haier_hr6107/call/answer"))
    hass.http.register_view(HR6107ActionView("hangup", "/api/haier_hr6107/call/hangup"))
    hass.http.register_view(HR6107ActionView("reject", "/api/haier_hr6107/call/reject"))
    hass.http.register_view(HR6107ActionView("unlock", "/api/haier_hr6107/unlock"))
    hass.http.register_view(HR6107WebRTCOfferView())
    hass.http.register_view(HR6107CardView())
    data["views_registered"] = True


def first_coordinator(hass: HomeAssistant):
    coordinators = hass.data.get(DOMAIN, {}).get("coordinators", {})
    if not coordinators:
        raise web.HTTPNotFound(text="HR-6107 integration is not configured")
    return next(iter(coordinators.values()))


def _backend_ws_url(base_url: str, path: str, token: str) -> str:
    parsed = urlparse(base_url)
    scheme = "wss" if parsed.scheme == "https" else "ws"
    query = urlencode({"token": token}) if token else ""
    return urlunparse(parsed._replace(scheme=scheme, path=path, params="", query=query, fragment=""))


class HR6107StateView(HomeAssistantView):
    url = "/api/haier_hr6107/state"
    name = "api:haier_hr6107:state"

    async def get(self, request):
        coordinator = first_coordinator(request.app["hass"])
        return web.json_response(coordinator.data or await coordinator.api.state())


class HR6107CallsView(HomeAssistantView):
    url = "/api/haier_hr6107/calls"
    name = "api:haier_hr6107:calls"
    requires_auth = True

    async def get(self, request):
        coordinator = first_coordinator(request.app["hass"])
        raw_limit = request.query.get("limit", "20")
        try:
            limit = max(1, min(int(raw_limit), 100))
        except ValueError:
            return web.json_response({"ok": False, "error": "invalid limit"}, status=400)
        try:
            return web.json_response(await coordinator.api.calls(limit=limit))
        except ClientResponseError as exc:
            return web.json_response(
                {"ok": False, "error": exc.message, "status": exc.status},
                status=exc.status,
            )


class HR6107SnapshotImageView(HomeAssistantView):
    url = "/api/haier_hr6107/snapshots/{snapshot_id}/image"
    name = "api:haier_hr6107:snapshot_image"
    requires_auth = True

    async def get(self, request, snapshot_id: str):
        try:
            snap_id = int(snapshot_id)
        except ValueError:
            return web.json_response({"ok": False, "error": "invalid snapshot_id"}, status=400)
        coordinator = first_coordinator(request.app["hass"])
        try:
            data, content_type = await coordinator.api.snapshot_image(snap_id)
        except ClientResponseError as exc:
            status = 404 if exc.status == 404 else exc.status
            return web.json_response(
                {"ok": False, "error": exc.message, "status": exc.status},
                status=status,
            )
        return web.Response(
            body=data,
            content_type=content_type.split(";")[0].strip() or "image/jpeg",
            headers={"Cache-Control": "private, max-age=300"},
        )


class HR6107MediaUrlsView(HomeAssistantView):
    url = "/api/haier_hr6107/media_urls"
    name = "api:haier_hr6107:media_urls"
    requires_auth = True

    async def get(self, request):
        hass = request.app["hass"]
        first_coordinator(hass)
        ttl = timedelta(minutes=MEDIA_SIGN_TTL_MINUTES)
        mjpeg_url = async_sign_path(hass, "/api/haier_hr6107/stream/mjpeg", ttl)
        audio_ws_url = async_sign_path(hass, "/api/haier_hr6107/ws/audio", ttl)
        return web.json_response(
            {
                "mjpeg_url": mjpeg_url,
                "audio_ws_url": audio_ws_url,
                "ttl_minutes": MEDIA_SIGN_TTL_MINUTES,
            }
        )


class HR6107MjpegStreamView(HomeAssistantView):
    url = "/api/haier_hr6107/stream/mjpeg"
    name = "api:haier_hr6107:stream_mjpeg"
    requires_auth = True

    async def get(self, request):
        coordinator = first_coordinator(request.app["hass"])
        api = coordinator.api
        timeout = ClientTimeout(total=None, sock_connect=5, sock_read=30)
        try:
            async with api._session.get(
                f"{api.base_url}/api/stream/mjpeg",
                headers=api._headers,
                timeout=timeout,
            ) as upstream:
                if upstream.status != 200:
                    return web.json_response(
                        {"ok": False, "error": f"upstream returned {upstream.status}"},
                        status=upstream.status,
                    )
                response = web.StreamResponse(
                    status=200,
                    headers={
                        "Content-Type": upstream.headers.get(
                            "Content-Type", "multipart/x-mixed-replace; boundary=frame"
                        ),
                        "Cache-Control": "no-store, no-cache, must-revalidate",
                        "Pragma": "no-cache",
                        "X-Accel-Buffering": "no",
                    },
                )
                await response.prepare(request)
                async for chunk in upstream.content.iter_chunked(16384):
                    if not chunk:
                        continue
                    await response.write(chunk)
                with suppress(Exception):
                    await response.write_eof()
                return response
        except (ConnectionResetError, asyncio.CancelledError, ClientError):
            return web.Response(status=499)


class HR6107AudioWsView(HomeAssistantView):
    url = "/api/haier_hr6107/ws/audio"
    name = "api:haier_hr6107:ws_audio"
    requires_auth = True

    async def get(self, request):
        coordinator = first_coordinator(request.app["hass"])
        api = coordinator.api
        client_ws = web.WebSocketResponse(heartbeat=30)
        await client_ws.prepare(request)

        ws_url = _backend_ws_url(api.base_url, "/ws/audio", api.token)
        try:
            async with api._session.ws_connect(
                ws_url,
                headers=api._headers,
                heartbeat=30,
                timeout=10,
            ) as upstream_ws:

                async def _upstream_to_client():
                    async for msg in upstream_ws:
                        if msg.type == WSMsgType.BINARY:
                            await client_ws.send_bytes(msg.data)
                        elif msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR):
                            return

                async def _client_to_upstream():
                    async for msg in client_ws:
                        if msg.type == WSMsgType.BINARY:
                            await upstream_ws.send_bytes(msg.data)
                        elif msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR):
                            return

                t1 = asyncio.create_task(_upstream_to_client())
                t2 = asyncio.create_task(_client_to_upstream())
                done, pending = await asyncio.wait(
                    {t1, t2},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task
                for task in done:
                    with suppress(Exception):
                        task.result()
        except (asyncio.CancelledError, ConnectionResetError, ClientError):
            pass
        finally:
            if not client_ws.closed:
                with suppress(Exception):
                    await client_ws.close()
        return client_ws


class HR6107QuickUnlockView(HomeAssistantView):
    url = "/api/haier_hr6107/quick_unlock"
    name = "api:haier_hr6107:quick_unlock"
    requires_auth = True

    async def post(self, request):
        coordinator = first_coordinator(request.app["hass"])
        result = await coordinator.async_quick_unlock(source="ha_http")
        status = 200 if result.get("ok") else 409
        return web.json_response(result, status=status)


class HR6107ActionView(HomeAssistantView):
    name = "api:haier_hr6107:action"

    def __init__(self, action: str, url: str) -> None:
        self.action = action
        self.url = url
        self.name = f"api:haier_hr6107:{action}"

    async def post(self, request):
        coordinator = first_coordinator(request.app["hass"])
        method = getattr(coordinator.api, self.action)
        try:
            result = await method()
            await coordinator.async_request_refresh()
            return web.json_response({"ok": True, "result": result})
        except ClientResponseError as exc:
            return web.json_response(
                {"ok": False, "error": exc.message, "status": exc.status},
                status=exc.status,
            )


class HR6107WebRTCOfferView(HomeAssistantView):
    url = "/api/haier_hr6107/webrtc/offer"
    name = "api:haier_hr6107:webrtc_offer"

    async def post(self, request):
        body = await request.json()
        coordinator = first_coordinator(request.app["hass"])
        try:
            result = await coordinator.api.webrtc_offer(body["sdp"], body.get("type", "offer"))
            return web.json_response(result)
        except ClientResponseError as exc:
            return web.json_response(
                {"ok": False, "error": exc.message, "status": exc.status},
                status=exc.status,
            )


class HR6107CardView(HomeAssistantView):
    url = "/haier_hr6107/card.js"
    name = "haier_hr6107:card"
    requires_auth = False

    async def get(self, request):
        path = request.app["hass"].config.path("custom_components/haier_hr6107/haier_hr6107_card.js")
        return web.FileResponse(
            path,
            headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
        )
