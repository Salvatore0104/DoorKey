from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import timedelta
from logging import getLogger
from typing import Any
from urllib.parse import urlencode, urlparse, urlunparse

from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import HR6107Api
from .const import (
    ACTION_QUICK_UNLOCK,
    ACTION_REJECT,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    NOTIFICATION_RESULT_TAG,
    NOTIFICATION_SNAPSHOT_TAG,
    NOTIFICATION_TAG,
    QUICK_UNLOCK_ANSWER_DELAY,
    QUICK_UNLOCK_HANGUP_DELAY,
    SNAPSHOT_SIGN_TTL_MINUTES,
)


class HR6107Coordinator(DataUpdateCoordinator[dict]):
    def __init__(self, hass, api: HR6107Api) -> None:
        super().__init__(
            hass,
            logger=getLogger(__name__),
            name=DOMAIN,
            update_interval=timedelta(seconds=DEFAULT_SCAN_INTERVAL),
        )
        self.api = api
        self._ws_task: asyncio.Task | None = None
        self._unsub_action = None
        self._last_call_key: str | None = None
        self._last_notified_snapshot_id: int | None = None
        self._notification_visible = False
        self._unlock_lock = asyncio.Lock()
        self._background_tasks: set[asyncio.Task] = set()

    async def _async_update_data(self) -> dict:
        try:
            data = await self.api.state()
            await self._handle_state(data)
            return data
        except Exception as exc:
            raise UpdateFailed(f"HR-6107 backend is not available: {exc}") from exc

    async def async_start(self) -> None:
        if self._ws_task is None or self._ws_task.done():
            self._ws_task = self.hass.loop.create_task(self._ws_loop())
        if self._unsub_action is None:
            self._unsub_action = self.hass.bus.async_listen(
                "mobile_app_notification_action",
                self._handle_notification_action,
            )

    async def async_stop(self) -> None:
        if self._unsub_action is not None:
            self._unsub_action()
            self._unsub_action = None
        if self._ws_task:
            self._ws_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._ws_task
            self._ws_task = None
        for task in list(self._background_tasks):
            task.cancel()
        if self._background_tasks:
            await asyncio.gather(*list(self._background_tasks), return_exceptions=True)

    def _spawn_task(self, coro) -> asyncio.Task:
        task = self.hass.async_create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    def _handle_notification_action(self, event) -> None:
        action = (event.data or {}).get("action")
        if action == ACTION_QUICK_UNLOCK:
            self.logger.info("Received iOS notification action: %s", action)
            self._spawn_task(self.async_quick_unlock(source="ios_notification"))
        elif action == ACTION_REJECT:
            self.logger.info("Received iOS notification action: %s", action)
            self._spawn_task(self.async_reject_or_hangup(source="ios_notification"))

    async def _ws_loop(self) -> None:
        while True:
            try:
                async with self.api._session.ws_connect(
                    self._ws_url(),
                    headers=self.api._headers,
                    heartbeat=30,
                    timeout=15,
                ) as ws:
                    async for msg in ws:
                        if msg.type.name != "TEXT":
                            continue
                        payload = msg.json()
                        if payload.get("type") == "state":
                            data = payload["data"]
                            self.async_set_updated_data(data)
                            await self._handle_state(data)
                        elif payload.get("type") == "event":
                            ev = payload.get("data") or {}
                            ev_data = ev.get("data") or {}
                            data = await self.api.state()
                            self.async_set_updated_data(data)
                            await self._handle_state(data)

                            snap_id = ev_data.get("snapshot_id")
                            trigger = ev_data.get("trigger")
                            if (
                                snap_id is not None
                                and trigger == "ring"
                                and self._notification_visible
                                and data.get("call_state") == "RINGING"
                                and int(snap_id) != self._last_notified_snapshot_id
                            ):
                                await self._notify_call(
                                    snapshot_id=int(snap_id),
                                    silent_update=True,
                                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.logger.debug("HR-6107 WebSocket disconnected: %s", exc)
                await asyncio.sleep(3)

    def _ws_url(self) -> str:
        parsed = urlparse(self.api.base_url)
        scheme = "wss" if parsed.scheme == "https" else "ws"
        query = urlencode({"token": self.api.token}) if self.api.token else ""
        return urlunparse(
            parsed._replace(scheme=scheme, path="/ws/events", params="", query=query, fragment="")
        )

    def _sign_snapshot_url(self, snapshot_id: int) -> str:
        raw_path = f"/api/haier_hr6107/snapshots/{int(snapshot_id)}/image"
        try:
            from homeassistant.components.http.auth import async_sign_path

            return async_sign_path(
                self.hass,
                raw_path,
                timedelta(minutes=SNAPSHOT_SIGN_TTL_MINUTES),
            )
        except Exception as exc:
            self.logger.debug("Falling back to unsigned snapshot path: %s", exc)
            return raw_path

    def _build_call_notification_payload(
        self,
        snapshot_id: int | None = None,
        silent_update: bool = False,
        title: str = "门禁来电",
        message: str = "501 门口机正在呼叫",
        tag: str | None = None,
        critical: bool = True,
    ) -> dict[str, Any]:
        actions = [
            {
                "action": ACTION_QUICK_UNLOCK,
                "title": "一键开门",
                "authenticationRequired": True,
                "icon": "sfsymbols:lock.open.fill",
            },
            {
                "action": "URI",
                "title": "查看画面",
                "uri": "/door-key/door",
                "icon": "sfsymbols:video.fill",
            },
            {
                "action": ACTION_REJECT,
                "title": "拒接",
                "destructive": True,
                "icon": "sfsymbols:phone.down.fill",
            },
        ]

        if snapshot_id is not None:
            # Send snapshot photo with a SEPARATE tag and passive interruption so it never
            # collapses/silences the initial loud ring alert on iOS APNs.
            effective_tag = tag or NOTIFICATION_SNAPSHOT_TAG
            signed_url = self._sign_snapshot_url(snapshot_id)
            data: dict[str, Any] = {
                "tag": effective_tag,
                "group": "hr6107",
                "url": "/door-key/door",
                "clickAction": "/door-key/door",
                "presentation_options": ["alert"],
                "ttl": 0,
                "priority": "high",
                "actions": actions,
                "image": signed_url,
                "push": {
                    "interruption-level": "passive",
                },
            }
        else:
            effective_tag = tag or NOTIFICATION_TAG
            if critical:
                push_cfg: dict[str, Any] = {
                    "interruption-level": "critical",
                    "sound": {
                        "name": "default",
                        "critical": 1,
                        "volume": 1.0,
                    },
                }
            else:
                push_cfg = {
                    "interruption-level": "time-sensitive",
                    "sound": "default",
                }
            data = {
                "tag": effective_tag,
                "group": "hr6107",
                "url": "/door-key/door",
                "clickAction": "/door-key/door",
                "presentation_options": ["alert", "badge", "sound"],
                "ttl": 0,
                "priority": "high",
                "actions": actions,
                "push": push_cfg,
            }

        return {
            "title": title,
            "message": message,
            "data": data,
        }

    async def _async_send_mobile_notifications(
        self,
        payload: dict[str, Any],
        target_service: str | None = None,
    ) -> int:
        services = [target_service] if target_service else self._mobile_notify_services()
        if not services:
            return 0
        sent = 0
        for service in services:
            try:
                await self.hass.services.async_call("notify", service, payload, blocking=True)
                sent += 1
            except Exception as exc:
                self.logger.warning("Failed to send HR-6107 notification to %s: %s", service, exc)
        return sent

    async def _send_result_notification(self, title: str, message: str) -> None:
        payload = {
            "title": title,
            "message": message,
            "data": {
                "tag": NOTIFICATION_RESULT_TAG,
                "group": "hr6107",
                "push": {"interruption-level": "time-sensitive", "sound": "default"},
                "presentation_options": ["alert", "sound"],
            },
        }
        await self._async_send_mobile_notifications(payload)

    async def _handle_state(self, data: dict) -> None:
        call_state = data.get("call_state")
        if call_state == "RINGING":
            key = str(data.get("last_call") or data.get("call_count") or "ringing")
            if key != self._last_call_key:
                notified = await self._notify_call()
                if notified:
                    self._last_call_key = key
            return

        if self._notification_visible and call_state in {"IDLE", "ENDING", "ERROR"}:
            await self._clear_call_notification()
        if call_state in {"IDLE", "ENDING", "ERROR"}:
            self._last_call_key = None

    async def _notify_call(
        self,
        snapshot_id: int | None = None,
        silent_update: bool = False,
    ) -> bool:
        services = self._mobile_notify_services()
        if not services:
            self.logger.warning("No mobile_app notify services found for HR-6107 call notification")
            await self._persistent_call_notification()
            return False

        if snapshot_id is not None:
            title = "门口实时抓拍"
            msg = "501 门口机抓拍已更新（长按可一键开门）"
        else:
            title = "门禁来电"
            msg = "501 门口机正在呼叫，长按可一键开门"

        payload = self._build_call_notification_payload(
            snapshot_id=snapshot_id,
            silent_update=silent_update,
            title=title,
            message=msg,
        )
        self.logger.info(
            "Sending HR-6107 call notification (snapshot_id=%s, silent=%s, tag=%s) to: %s",
            snapshot_id,
            silent_update,
            payload["data"]["tag"],
            ", ".join(services),
        )
        sent = await self._async_send_mobile_notifications(payload)
        if snapshot_id is None and not silent_update:
            await self._persistent_call_notification()
        if snapshot_id is not None and sent > 0:
            self._last_notified_snapshot_id = snapshot_id
        if sent > 0:
            self._notification_visible = True
            return True
        return False

    async def _clear_call_notification(self) -> None:
        for tag in (NOTIFICATION_TAG, NOTIFICATION_SNAPSHOT_TAG):
            payload = {"message": "clear_notification", "data": {"tag": tag}}
            for service in self._mobile_notify_services():
                try:
                    await self.hass.services.async_call("notify", service, payload, blocking=False)
                except Exception as exc:
                    self.logger.debug("Failed clearing notification tag=%s on %s: %s", tag, service, exc)
        await self.hass.services.async_call(
            "persistent_notification",
            "dismiss",
            {"notification_id": NOTIFICATION_TAG},
            blocking=False,
        )
        self._notification_visible = False
        self._last_notified_snapshot_id = None

    async def _persistent_call_notification(self) -> None:
        await self.hass.services.async_call(
            "persistent_notification",
            "create",
            {
                "notification_id": NOTIFICATION_TAG,
                "title": "门禁来电",
                "message": "[501 门口机正在呼叫](/door-key/door)",
            },
            blocking=False,
        )

    async def async_quick_unlock(self, source: str = "ios_notification") -> dict[str, Any]:
        async with self._unlock_lock:
            try:
                state = await self.api.state()
                call_state = state.get("call_state")
                if call_state == "RINGING":
                    await self.api.answer()
                    await asyncio.sleep(QUICK_UNLOCK_ANSWER_DELAY)
                    await self.api.unlock()
                    await self._clear_call_notification()
                    await self._send_result_notification("门禁已开门", "已自动接听并为 501 开门")
                    await asyncio.sleep(QUICK_UNLOCK_HANGUP_DELAY)
                    with suppress(Exception):
                        await self.api.hangup()
                    await self.async_request_refresh()
                    return {"ok": True, "flow": "answer_unlock_hangup", "source": source}

                if call_state == "ACTIVE":
                    await self.api.unlock()
                    await self._send_result_notification("门禁已开门", "已为 501 开门")
                    await self.async_request_refresh()
                    return {"ok": True, "flow": "unlock", "source": source}

                await self._send_result_notification(
                    "开门未执行",
                    "当前已无来电通话（呼叫可能已超时或挂断）",
                )
                return {"ok": False, "reason": "no_active_call", "call_state": call_state, "source": source}
            except Exception as exc:
                self.logger.warning("HR-6107 quick_unlock failed (source=%s): %s", source, exc)
                await self._send_result_notification("开门失败", f"执行失败：{exc}")
                return {"ok": False, "error": str(exc), "source": source}

    async def async_reject_or_hangup(self, source: str = "ios_notification") -> dict[str, Any]:
        try:
            state = await self.api.state()
            call_state = state.get("call_state")
            if call_state == "RINGING":
                await self.api.reject()
                await self._clear_call_notification()
                await self._send_result_notification("已拒接门禁来电", "501 呼叫已拒接")
                await self.async_request_refresh()
                return {"ok": True, "action": "reject", "source": source}
            if call_state in {"CONNECTING", "ACTIVE"}:
                await self.api.hangup()
                await self._clear_call_notification()
                await self._send_result_notification("已挂断门禁通话", "501 通话已挂断")
                await self.async_request_refresh()
                return {"ok": True, "action": "hangup", "source": source}
            await self._clear_call_notification()
            return {"ok": False, "reason": "no_active_call", "call_state": call_state, "source": source}
        except Exception as exc:
            self.logger.warning("HR-6107 reject/hangup failed (source=%s): %s", source, exc)
            return {"ok": False, "error": str(exc), "source": source}

    async def async_send_test_notification(
        self,
        service: str | None = None,
        include_latest_snapshot: bool = False,
        critical: bool = True,
    ) -> dict[str, Any]:
        snapshot_id: int | None = None
        if include_latest_snapshot:
            try:
                snaps_res = await self.api.snapshots(limit=1)
                snaps = snaps_res.get("snapshots") or []
                if snaps:
                    snapshot_id = int(snaps[0]["id"])
            except Exception as exc:
                self.logger.debug("Could not fetch latest snapshot for test notification: %s", exc)

        alert_payload = self._build_call_notification_payload(
            snapshot_id=None,
            silent_update=False,
            title="门禁通知测试",
            message="501 门禁推送测试（长按可看到一键开门/查看画面/拒接按钮）",
            tag="hr6107_test",
            critical=critical,
        )
        sent = await self._async_send_mobile_notifications(alert_payload, target_service=service)

        if snapshot_id is not None:
            snap_payload = self._build_call_notification_payload(
                snapshot_id=snapshot_id,
                silent_update=True,
                title="门禁抓拍测试",
                message="最新门口抓拍照片测试",
                tag="hr6107_test_snapshot",
            )
            await self._async_send_mobile_notifications(snap_payload, target_service=service)

        return {"ok": sent > 0, "sent": sent, "snapshot_id": snapshot_id, "critical": critical}

    def _mobile_notify_services(self) -> list[str]:
        notify = self.hass.services.async_services().get("notify", {})
        return sorted(service for service in notify if service.startswith("mobile_app_"))
