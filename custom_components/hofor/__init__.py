"""HOFOR Tastselv Service integration."""

from __future__ import annotations

import logging
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.event import async_track_time_interval

from .api import HoforClient, HoforConnectionError
from .const import CONF_BS_NUMBER, CONF_COOKIES, CONF_CUSTOMER_NUMBER

_LOGGER = logging.getLogger(__name__)
KEEPALIVE_INTERVAL = timedelta(minutes=5)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up from a config entry."""
    session = async_create_clientsession(hass)
    client = HoforClient(
        session, entry.data[CONF_CUSTOMER_NUMBER], entry.data[CONF_BS_NUMBER]
    )
    client.import_cookies(entry.data.get(CONF_COOKIES, []))
    entry.runtime_data = client
    state = {"reauth": False}

    def _save_cookies() -> None:
        cookies = client.export_cookies()
        if cookies != entry.data.get(CONF_COOKIES):
            hass.config_entries.async_update_entry(
                entry, data={**entry.data, CONF_COOKIES: cookies}
            )

    def _need_reauth(reason: str) -> None:
        if not state["reauth"]:
            state["reauth"] = True
            _LOGGER.warning("HOFOR: session ended (%s), asking for a new login", reason)
            entry.async_start_reauth(hass)

    async def _keep_alive(_now=None) -> None:
        if state["reauth"]:
            return
        try:
            ok = await client.keep_alive()
        except HoforConnectionError as err:
            _LOGGER.debug("HOFOR keep-alive failed: %s", err)
            return
        if ok:
            _save_cookies()
        else:
            _need_reauth("keep-alive")

    async def _start() -> None:
        try:
            if not await client.is_logged_in():
                _need_reauth("startup")
                return
            _save_cookies()
            await client.discover()
            _LOGGER.warning("HOFOR discovery: done")
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("HOFOR discovery failed: %r", err)

    entry.async_on_unload(
        async_track_time_interval(hass, _keep_alive, KEEPALIVE_INTERVAL)
    )
    entry.async_create_background_task(hass, _start(), "hofor_start")
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload."""
    return True
