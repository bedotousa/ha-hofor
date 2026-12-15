"""HOFOR Tastselv Service integration."""

from __future__ import annotations

import logging
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.event import async_call_later, async_track_time_interval

from .api import HoforClient, HoforConnectionError
from .const import (
    CONF_BS_NUMBER,
    CONF_COOKIES,
    CONF_CUSTOMER_NUMBER,
    CONF_EK_CUSTOMER,
    CONF_EK_METER,
    CONF_EK_URL,
    CONF_KIND,
    KIND_ECONOMY,
    KIND_ENERGYKEY,
)
from .economy import EconomyCoordinator
from .coordinator import HoforCoordinator
from .ek_api import DEFAULT_EK_URL, EnergyKeyClient
from .ek_coordinator import EnergyKeyCoordinator

_LOGGER = logging.getLogger(__name__)
KEEPALIVE_INTERVAL = timedelta(minutes=5)
PLATFORMS = [Platform.SENSOR]
ECONOMY_PLATFORMS = [Platform.SENSOR, Platform.NUMBER]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up from a config entry."""
    if entry.data.get(CONF_KIND) == KIND_ECONOMY:
        economy = EconomyCoordinator(hass, entry)
        await economy.async_config_entry_first_refresh()
        entry.runtime_data = economy
        await hass.config_entries.async_forward_entry_setups(entry, ECONOMY_PLATFORMS)

        async def _after_start(_now) -> None:
            # the water entry may read HOFOR's bills after this entry's first run
            await economy.async_request_refresh()

        entry.async_on_unload(async_call_later(hass, 180, _after_start))
        return True
    if entry.data.get(CONF_KIND) == KIND_ENERGYKEY:
        client = EnergyKeyClient(
            async_create_clientsession(hass),
            entry.data.get(CONF_EK_URL, DEFAULT_EK_URL),
            entry.data[CONF_EK_CUSTOMER],
            entry.data[CONF_EK_METER],
        )
        ek = EnergyKeyCoordinator(hass, entry, client)
        await ek.async_config_entry_first_refresh()
        entry.runtime_data = ek
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        return True

    session = async_create_clientsession(hass)
    client = HoforClient(
        session, entry.data[CONF_CUSTOMER_NUMBER], entry.data[CONF_BS_NUMBER]
    )
    client.import_cookies(entry.data.get(CONF_COOKIES, []))

    if not await _safe_logged_in(client):
        raise ConfigEntryAuthFailed("HOFOR session ended")

    def _save_cookies() -> None:
        cookies = client.export_cookies()
        if cookies != entry.data.get(CONF_COOKIES):
            hass.config_entries.async_update_entry(
                entry, data={**entry.data, CONF_COOKIES: cookies}
            )

    coordinator = HoforCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    _save_cookies()

    async def _keep_alive(_now=None) -> None:
        try:
            ok = await client.keep_alive()
        except HoforConnectionError as err:
            _LOGGER.debug("HOFOR keep-alive failed: %s", err)
            return
        if ok:
            _save_cookies()
        else:
            _LOGGER.warning("HOFOR: session ended, asking for a new login")
            entry.async_start_reauth(hass)

    entry.async_on_unload(
        async_track_time_interval(hass, _keep_alive, KEEPALIVE_INTERVAL)
    )
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _safe_logged_in(client: HoforClient) -> bool:
    try:
        return await client.is_logged_in()
    except HoforConnectionError:
        return True  # network trouble: let the coordinator retry


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload."""
    platforms = ECONOMY_PLATFORMS if entry.data.get(CONF_KIND) == KIND_ECONOMY else PLATFORMS
    return await hass.config_entries.async_unload_platforms(entry, platforms)
