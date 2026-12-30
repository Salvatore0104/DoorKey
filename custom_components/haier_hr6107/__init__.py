from __future__ import annotations

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import HR6107Api
from .const import (
    CONF_BASE_URL,
    CONF_TOKEN,
    DOMAIN,
    PLATFORMS,
    SERVICE_QUICK_UNLOCK,
    SERVICE_TEST_NOTIFICATION,
)
from .coordinator import HR6107Coordinator
from .views import first_coordinator, register_views

TEST_NOTIFICATION_SCHEMA = vol.Schema(
    {
        vol.Optional("service"): str,
        vol.Optional("include_latest_snapshot", default=False): bool,
        vol.Optional("critical", default=True): bool,
    }
)


def _register_services(hass: HomeAssistant) -> None:
    if not hass.services.has_service(DOMAIN, SERVICE_QUICK_UNLOCK):

        async def _handle_quick_unlock(call: ServiceCall) -> None:
            coordinator = first_coordinator(hass)
            await coordinator.async_quick_unlock(source="ha_service")

        hass.services.async_register(DOMAIN, SERVICE_QUICK_UNLOCK, _handle_quick_unlock)

    if not hass.services.has_service(DOMAIN, SERVICE_TEST_NOTIFICATION):

        async def _handle_test_notification(call: ServiceCall) -> None:
            coordinator = first_coordinator(hass)
            await coordinator.async_send_test_notification(
                service=call.data.get("service"),
                include_latest_snapshot=call.data.get("include_latest_snapshot", False),
                critical=call.data.get("critical", True),
            )

        hass.services.async_register(
            DOMAIN,
            SERVICE_TEST_NOTIFICATION,
            _handle_test_notification,
            schema=TEST_NOTIFICATION_SCHEMA,
        )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    api = HR6107Api(
        async_get_clientsession(hass),
        entry.data[CONF_BASE_URL],
        entry.data.get(CONF_TOKEN, ""),
    )
    coordinator = HR6107Coordinator(hass, api)
    await coordinator.async_config_entry_first_refresh()

    hass.data.setdefault(DOMAIN, {}).setdefault("coordinators", {})[entry.entry_id] = coordinator
    entry.runtime_data = coordinator

    register_views(hass)
    _register_services(hass)
    await coordinator.async_start()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    coordinator = entry.runtime_data
    await coordinator.async_stop()
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    coordinators = hass.data.get(DOMAIN, {}).get("coordinators", {})
    coordinators.pop(entry.entry_id, None)
    if not coordinators:
        if hass.services.has_service(DOMAIN, SERVICE_QUICK_UNLOCK):
            hass.services.async_remove(DOMAIN, SERVICE_QUICK_UNLOCK)
        if hass.services.has_service(DOMAIN, SERVICE_TEST_NOTIFICATION):
            hass.services.async_remove(DOMAIN, SERVICE_TEST_NOTIFICATION)
    return unloaded
