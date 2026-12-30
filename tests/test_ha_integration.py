from __future__ import annotations

import asyncio
import sys
import types
from types import SimpleNamespace
from unittest.mock import AsyncMock


def _install_stubs():
    # Minimal voluptuous stub (only needed when importing package in hr6107 image)
    if "voluptuous" not in sys.modules:
        vol = types.ModuleType("voluptuous")
        vol.Schema = lambda x: x
        vol.Optional = lambda *a, **kw: a[0]
        vol.Required = lambda *a, **kw: a[0]
        sys.modules["voluptuous"] = vol

    # Minimal aiohttp stub (only needed so api.py/views.py import cleanly in hr6107 image)
    if "aiohttp" not in sys.modules:
        aiohttp = types.ModuleType("aiohttp")
        aiohttp.ClientError = type("ClientError", (Exception,), {})
        aiohttp.ClientResponseError = type("ClientResponseError", (aiohttp.ClientError,), {"status": 500, "message": ""})
        aiohttp.ClientSession = object
        aiohttp.ClientTimeout = lambda **kw: kw
        aiohttp.WSMsgType = types.SimpleNamespace(BINARY=2, TEXT=1, CLOSE=8, CLOSED=257, ERROR=258)
        aiohttp.web = types.SimpleNamespace(
            HTTPNotFound=Exception,
            json_response=lambda *a, **kw: (a, kw),
            Response=object,
            StreamResponse=object,
            WebSocketResponse=object,
            FileResponse=object,
        )
        sys.modules["aiohttp"] = aiohttp

    # Minimal homeassistant stubs for coordinator unit tests
    if "homeassistant" not in sys.modules:
        ha = types.ModuleType("homeassistant")
        config_entries = types.ModuleType("homeassistant.config_entries")
        config_entries.ConfigEntry = object
        core = types.ModuleType("homeassistant.core")
        core.HomeAssistant = object
        core.ServiceCall = object
        helpers = types.ModuleType("homeassistant.helpers")
        aiohttp_client = types.ModuleType("homeassistant.helpers.aiohttp_client")
        aiohttp_client.async_get_clientsession = lambda hass: None
        uc = types.ModuleType("homeassistant.helpers.update_coordinator")
        components = types.ModuleType("homeassistant.components")
        http = types.ModuleType("homeassistant.components.http")
        http.HomeAssistantView = object
        http_auth = types.ModuleType("homeassistant.components.http.auth")

        class _FakeCoordinator:
            def __class_getitem__(cls, item):
                return cls

            def __init__(self, hass, logger=None, name=None, update_interval=None):
                self.hass = hass
                self.logger = logger
                self.name = name
                self.update_interval = update_interval
                self.data = None

            def async_set_updated_data(self, data):
                self.data = data

            async def async_request_refresh(self):
                if hasattr(self, "_async_update_data"):
                    self.data = await self._async_update_data()

        uc.DataUpdateCoordinator = _FakeCoordinator
        uc.UpdateFailed = type("UpdateFailed", (Exception,), {})
        http_auth.async_sign_path = lambda hass, path, expiry: f"{path}?authSig=test-sig"

        sys.modules["homeassistant"] = ha
        sys.modules["homeassistant.config_entries"] = config_entries
        sys.modules["homeassistant.core"] = core
        sys.modules["homeassistant.helpers"] = helpers
        sys.modules["homeassistant.helpers.aiohttp_client"] = aiohttp_client
        sys.modules["homeassistant.helpers.update_coordinator"] = uc
        sys.modules["homeassistant.components"] = components
        sys.modules["homeassistant.components.http"] = http
        sys.modules["homeassistant.components.http.auth"] = http_auth


class _FakeServices:
    def __init__(self, mobile_services: list[str], failing: set[str] | None = None):
        self._mobile = mobile_services
        self._failing = failing or set()
        self.calls: list[tuple[str, str, dict, bool]] = []

    def async_services(self):
        return {"notify": {name: {} for name in self._mobile}}

    async def async_call(self, domain, service, data, blocking=False):
        self.calls.append((domain, service, data, blocking))
        if service in self._failing:
            raise RuntimeError(f"push failed for {service}")


class _FakeBus:
    def __init__(self):
        self.listeners: dict[str, list] = {}

    def async_listen(self, event_type, callback):
        self.listeners.setdefault(event_type, []).append(callback)

        def _unsub():
            self.listeners[event_type].remove(callback)

        return _unsub

    def fire(self, event_type, data):
        ev = SimpleNamespace(event_type=event_type, data=data)
        for cb in list(self.listeners.get(event_type, [])):
            cb(ev)


class _FakeHass:
    def __init__(self, mobile_services: list[str], failing: set[str] | None = None):
        self.services = _FakeServices(mobile_services, failing=failing)
        self.bus = _FakeBus()
        self.tasks: list[asyncio.Task] = []

    def async_create_task(self, coro):
        task = asyncio.create_task(coro)
        self.tasks.append(task)
        return task


def _load_coordinator_module():
    _install_stubs()
    from custom_components.haier_hr6107 import coordinator as coord_mod

    return coord_mod


def test_call_notification_payload_initial_and_snapshot_update():
    coord_mod = _load_coordinator_module()
    hass = _FakeHass(["mobile_app_iphone_1", "mobile_app_iphone_2"])
    coord = coord_mod.HR6107Coordinator(hass, api=SimpleNamespace())

    initial = coord._build_call_notification_payload()
    assert initial["data"]["tag"] == "hr6107_call"
    assert initial["data"]["push"]["interruption-level"] == "critical"
    assert initial["data"]["push"]["sound"] == {"name": "default", "critical": 1, "volume": 1.0}
    assert initial["data"]["presentation_options"] == ["alert", "badge", "sound"]
    assert "image" not in initial["data"]
    assert "attachment" not in initial["data"]
    actions = {a["action"]: a for a in initial["data"]["actions"]}
    assert actions["HR6107_QUICK_UNLOCK"]["authenticationRequired"] is True
    assert "HR6107_REJECT" in actions
    assert actions["URI"]["uri"] == "/door-key/door"

    non_critical = coord._build_call_notification_payload(critical=False)
    assert non_critical["data"]["push"]["interruption-level"] == "time-sensitive"
    assert non_critical["data"]["push"]["sound"] == "default"

    updated = coord._build_call_notification_payload(snapshot_id=7, silent_update=True)
    # Must use a SEPARATE tag and passive interruption so it never silences hr6107_call
    assert updated["data"]["tag"] == "hr6107_call_snapshot"
    assert updated["data"]["tag"] != initial["data"]["tag"]
    assert updated["data"]["push"]["interruption-level"] == "passive"
    assert "sound" not in updated["data"]["push"]
    assert updated["data"]["image"] == "/api/haier_hr6107/snapshots/7/image?authSig=test-sig"
    assert "attachment" not in updated["data"]


def test_clear_call_notification_clears_both_tags():
    coord_mod = _load_coordinator_module()
    hass = _FakeHass(["mobile_app_iphone_1"])
    coord = coord_mod.HR6107Coordinator(hass, api=SimpleNamespace())
    coord._notification_visible = True
    coord._last_notified_snapshot_id = 5

    asyncio.run(coord._clear_call_notification())
    cleared_tags = [
        c[2]["data"]["tag"]
        for c in hass.services.calls
        if c[0] == "notify" and c[2].get("message") == "clear_notification"
    ]
    assert "hr6107_call" in cleared_tags
    assert "hr6107_call_snapshot" in cleared_tags
    assert coord._notification_visible is False
    assert coord._last_notified_snapshot_id is None


def test_multi_device_send_isolates_failure():
    coord_mod = _load_coordinator_module()
    hass = _FakeHass(["mobile_app_bad", "mobile_app_good"], failing={"mobile_app_bad"})
    coord = coord_mod.HR6107Coordinator(hass, api=SimpleNamespace())

    async def run():
        payload = coord._build_call_notification_payload()
        sent = await coord._async_send_mobile_notifications(payload)
        assert sent == 1
        called_services = [c[1] for c in hass.services.calls if c[0] == "notify"]
        assert called_services == ["mobile_app_bad", "mobile_app_good"]

    asyncio.run(run())


def test_quick_unlock_flows(monkeypatch):
    coord_mod = _load_coordinator_module()
    monkeypatch.setattr(coord_mod, "QUICK_UNLOCK_ANSWER_DELAY", 0)
    monkeypatch.setattr(coord_mod, "QUICK_UNLOCK_HANGUP_DELAY", 0)

    async def run():
        order: list[str] = []
        api = SimpleNamespace(
            state=AsyncMock(return_value={"call_state": "RINGING"}),
            answer=AsyncMock(side_effect=lambda: order.append("answer")),
            unlock=AsyncMock(side_effect=lambda: order.append("unlock")),
            hangup=AsyncMock(side_effect=lambda: order.append("hangup")),
            reject=AsyncMock(side_effect=lambda: order.append("reject")),
        )
        hass = _FakeHass(["mobile_app_iphone"])
        coord = coord_mod.HR6107Coordinator(hass, api=api)

        res_ring = await coord.async_quick_unlock(source="ios_notification")
        assert res_ring["ok"] is True
        assert res_ring["flow"] == "answer_unlock_hangup"
        assert order == ["answer", "unlock", "hangup"]
        assert any(c[2].get("title") == "门禁已开门" for c in hass.services.calls if c[0] == "notify")

        # ACTIVE flow should call unlock only
        order.clear()
        api.state = AsyncMock(return_value={"call_state": "ACTIVE"})
        res_active = await coord.async_quick_unlock(source="ios_notification")
        assert res_active["ok"] is True
        assert res_active["flow"] == "unlock"
        assert order == ["unlock"]

        # IDLE flow should not call answer/unlock
        order.clear()
        api.state = AsyncMock(return_value={"call_state": "IDLE"})
        res_idle = await coord.async_quick_unlock(source="ios_notification")
        assert res_idle["ok"] is False
        assert order == []
        assert any(c[2].get("title") == "开门未执行" for c in hass.services.calls if c[0] == "notify")

    asyncio.run(run())


def test_notification_action_event_dispatches(monkeypatch):
    coord_mod = _load_coordinator_module()
    monkeypatch.setattr(coord_mod, "QUICK_UNLOCK_ANSWER_DELAY", 0)
    monkeypatch.setattr(coord_mod, "QUICK_UNLOCK_HANGUP_DELAY", 0)

    async def run():
        api = SimpleNamespace(
            state=AsyncMock(return_value={"call_state": "RINGING"}),
            answer=AsyncMock(return_value={"ok": True}),
            unlock=AsyncMock(return_value={"ok": True}),
            hangup=AsyncMock(return_value={"ok": True}),
            reject=AsyncMock(return_value={"ok": True}),
        )
        hass = _FakeHass(["mobile_app_iphone"])
        coord = coord_mod.HR6107Coordinator(hass, api=api)
        coord._unsub_action = hass.bus.async_listen(
            "mobile_app_notification_action",
            coord._handle_notification_action,
        )

        hass.bus.fire("mobile_app_notification_action", {"action": "HR6107_REJECT"})
        await asyncio.gather(*hass.tasks)
        assert api.reject.await_count == 1

        hass.tasks.clear()
        hass.bus.fire("mobile_app_notification_action", {"action": "HR6107_QUICK_UNLOCK"})
        await asyncio.gather(*hass.tasks)
        assert api.answer.await_count == 1
        assert api.unlock.await_count == 1

    asyncio.run(run())
